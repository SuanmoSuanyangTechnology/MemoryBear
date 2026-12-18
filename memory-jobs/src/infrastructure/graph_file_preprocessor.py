"""Multimodal file preprocessing for the normal graph write (API parity).

Ports the API's ``WritePipeline._preprocess_files`` + ``MemoryPerceptualService``
+ the processing subset of ``MultimodalService``. For each attached file it
reuses an existing ``memory_perceptual`` row by URL, otherwise summarises the
file with the configured multimodal model, persists the row, and injects the
summary into the message content as ``<input-file-summary>...</input-file-summary>``.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import logging
import os
import re
import struct
import uuid
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from ipaddress import ip_address
from typing import Any
from urllib.parse import unquote, urlparse

import httpx
import json_repair
import magic
import sqlalchemy as sa
from sqlalchemy.orm import Session

from src.config import JobsSettings
from src.domain.shared.ids import ModelConfigId, TenantId
from src.domain.write.graph.files import (
    FileInput,
    FileType,
    PerceptualSnapshot,
    PerceptualType,
    TransferMethod,
)
from src.infrastructure.file_service import FileServiceClient, FileServiceError
from src.models import (
    EndUser,
    MemoryPerceptualModel,
    ModelBase,
    ModelConfig,
    Workspace,
)

logger = logging.getLogger(__name__)

_PERPETUAL_MARKER = "/storage/permanent/"
_TEXT_MIME = {"text/plain", "text/x-markdown"}
_PDF_MIME = {"application/pdf"}
_DOC_MIME = {
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
_XLSX_MIME = {
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel",
}
_CSV_MIME = {"text/csv", "application/csv"}
_JSON_MIME = {"application/json"}
_OPENAI_AUDIO_FORMAT_ALIASES = {
    "mpeg": "mp3",
    "x-mpeg": "mp3",
    "x-wav": "wav",
    "wave": "wav",
    "x-m4a": "m4a",
    "oga": "ogg",
}
_DEFAULT_INLINE_MAX_SIZE = {
    FileType.IMAGE: 20 * 1024 * 1024,
    FileType.AUDIO: 50 * 1024 * 1024,
}
_VIDEO_UNAVAILABLE_HINT = (
    "[视频发送失败：存储地址模型侧不可达（本地存储或内网地址）。"
    "管理员请将对象存储（OSS/S3/MinIO）配置为公网可达后重试，"
    "或接入 provider Files API 支持本地存储视频。]"
)
_FILE_TYPE_LABELS = {
    FileType.IMAGE: "图片",
    FileType.AUDIO: "音频",
    FileType.VIDEO: "视频",
    FileType.DOCUMENT: "文档",
}


class _FileFailure(Exception):
    pass


def _sanitize_text(value: str) -> str:
    return value.replace("\x00", "")


def _detect_media_type(content: bytes, declared_type: str | None, fallback: str) -> str:
    """API parity: sniff the content first, then fall back to declared type."""
    try:
        detected_type = magic.from_buffer(content, mime=True)
    except Exception:  # noqa: BLE001 - same degradation as the API helper
        detected_type = None

    if detected_type and detected_type != "application/octet-stream":
        return detected_type.split(";", 1)[0].strip()
    if declared_type:
        return declared_type.split(";", 1)[0].strip()
    return fallback


def _build_data_url(content: bytes, declared_type: str | None, fallback: str) -> str:
    media_type = _detect_media_type(content, declared_type, fallback)
    encoded = base64.b64encode(content).decode("utf-8")
    return f"data:{media_type};base64,{encoded}"


def _build_audio_data_url(content: bytes) -> str:
    encoded = base64.b64encode(content).decode("utf-8")
    return f"data:;base64,{encoded}"


class _OpenAIStrategy:
    def __init__(self, file: FileInput) -> None:
        self.file = file

    def format_image(
        self, url: str | None, content: bytes | None = None
    ) -> tuple[bool, dict[str, Any]]:
        image_source = (
            _build_data_url(content, self.file.file_type, "image/jpeg")
            if content is not None
            else url
        )
        if not image_source:
            return False, {"type": "text", "text": "[图片文件缺少可用内容]"}
        return True, {"type": "image_url", "image_url": {"url": image_source}}

    def format_document(self, file_name: str, text: str) -> tuple[bool, dict[str, Any]]:
        return True, {
            "type": "text",
            "text": f'<document name="{file_name}">\n文档内容：\n{text}\n</document>',
        }

    def format_audio(
        self, file_type: str, url: str | None, content: bytes | None = None
    ) -> tuple[bool, dict[str, Any]]:
        try:
            audio_data = content
            if audio_data is None:
                if not url:
                    raise ValueError("音频文件缺少可用内容")
                with httpx.Client(timeout=30.0, trust_env=False) as client:
                    response = client.get(url, follow_redirects=True)
                    response.raise_for_status()
                    audio_data = response.content
                    self.file.set_content(audio_data)
            file_ext = (
                file_type.split("/")[-1] if file_type and "/" in file_type else None
            )
            if not file_ext:
                content_type = _detect_media_type(
                    audio_data, self.file.file_type, "audio/wav"
                )
                file_ext = (
                    content_type.split("/")[-1].split(";", 1)[0].strip()
                    if "/" in content_type
                    else None
                )
            if not file_ext and url:
                file_ext = url.split("?", 1)[0].rsplit(".", 1)[-1].lower() or None
            file_ext = "wav" if not file_ext else file_ext.lower()
            file_ext = _OPENAI_AUDIO_FORMAT_ALIASES.get(file_ext, file_ext)
            return True, {
                "type": "input_audio",
                "input_audio": {
                    "data": _build_audio_data_url(audio_data),
                    "format": file_ext,
                },
            }
        except Exception as exc:  # noqa: BLE001
            return False, {"type": "text", "text": f"[音频处理失败: {exc}]"}

    def format_video(
        self, url: str | None, content: bytes | None = None
    ) -> tuple[bool, dict[str, Any]]:
        if content is not None:
            return False, {
                "type": "text",
                "text": "[视频处理失败：当前接口仅支持以 URL 方式发送视频]",
            }
        if not url:
            return False, {"type": "text", "text": "[视频文件缺少可用 URL]"}
        return True, {"type": "video_url", "video_url": {"url": url}}


class _BedrockStrategy:
    def __init__(self, file: FileInput) -> None:
        self.file = file

    def format_image(
        self, url: str | None, content: bytes | None = None
    ) -> tuple[bool, dict[str, Any]]:
        if content is None:
            if not url:
                return False, {"type": "text", "text": "[图片文件缺少可用内容]"}
            with httpx.Client(timeout=30.0, trust_env=False) as client:
                response = client.get(url, follow_redirects=True)
                response.raise_for_status()
                content = response.content
                self.file.set_content(content)
        media_type = _detect_media_type(content, self.file.file_type, "image/jpeg")
        if not media_type.startswith("image/"):
            media_type = "image/jpeg"
        return True, {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": base64.b64encode(content).decode("utf-8"),
            },
        }

    def format_document(self, file_name: str, text: str) -> tuple[bool, dict[str, Any]]:
        text_bytes = f"文档内容：\n{text}\n".encode()
        return True, {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": "text/plain",
                "data": base64.b64encode(text_bytes).decode("utf-8"),
            },
        }

    def format_audio(
        self, file_type: str, url: str | None, content: bytes | None = None
    ) -> tuple[bool, dict[str, Any]]:
        return False, {"type": "text", "text": "[音频文件：当前 provider 不支持原生音频]"}

    def format_video(
        self, url: str | None, content: bytes | None = None
    ) -> tuple[bool, dict[str, Any]]:
        return False, {"type": "text", "text": "[视频文件：当前 provider 暂不支持]"}


def _strategy_for(provider: str, file: FileInput) -> Any:
    if provider in {"bedrock", "anthropic"}:
        return _BedrockStrategy(file)
    return _OpenAIStrategy(file)


class GraphFilePreprocessor:
    """Sync port of ``WritePipeline._preprocess_files``."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Session],
        settings: JobsSettings,
        chat_models: Any,
        file_service: FileServiceClient | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._chat_models = chat_models
        self._file_service = file_service or FileServiceClient(settings)

    # ── public entry ────────────────────────────────────────────────────

    def preprocess_files(
        self,
        *,
        messages: list[dict[str, Any]],
        end_user_id: str,
        memory_config: Any,
    ) -> None:
        if not messages:
            return
        for msg in messages:
            files = msg.get("files") or []
            if not files:
                msg["file_content"] = []
                continue
            msg["file_content"] = []
            for file_info in files:
                url = file_info.get("url", "")
                if not url:
                    url = self._resolve_upload_file_url(file_info)
                    if url:
                        file_info = {**file_info, "url": url}
                if not url:
                    logger.warning(
                        "[graph-write] file has no reachable URL, skipping perceptual memory: "
                        "type=%s transfer_method=%s upload_file_id=%s",
                        file_info.get("type"),
                        file_info.get("transfer_method"),
                        file_info.get("upload_file_id"),
                    )
                    continue
                try:
                    file_object = self._find_existing(end_user_id, url)
                    if file_object is None:
                        file_data = dict(file_info)
                        if "transfer_method" not in file_data:
                            file_data["transfer_method"] = (
                                "remote_url" if file_data.get("url") else "local_file"
                            )
                        file_object = self._generate_perceptual_memory(
                            end_user_id=end_user_id,
                            memory_config=memory_config,
                            file=FileInput(**file_data),
                            content=msg.get("content") or None,
                        )
                    if file_object is None:
                        continue
                    if file_object.summary:
                        summary_tag = (
                            f"<input-file-summary>{file_object.summary}"
                            "</input-file-summary>"
                        )
                        current = msg.get("content") or ""
                        if summary_tag not in current:
                            msg["content"] = current + summary_tag
                    msg["file_content"].append(
                        (file_object, file_info.get("type", ""))
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "[graph-write] file preprocessing failed: url=%s err=%s",
                        url,
                        exc,
                        exc_info=True,
                    )

    # ── existing perceptual lookup ──────────────────────────────────────

    def _find_existing(self, end_user_id: str, url: str) -> PerceptualSnapshot | None:
        with self._session_factory() as session:
            rows = list(
                session.execute(
                    sa.select(MemoryPerceptualModel).where(
                        MemoryPerceptualModel.file_path == url,
                        MemoryPerceptualModel.end_user_id == uuid.UUID(str(end_user_id)),
                    )
                ).scalars()
            )
            if not rows:
                return None
            memory = max(rows, key=lambda m: m.created_time or datetime.min)
            return PerceptualSnapshot(
                id=memory.id,
                end_user_id=end_user_id,
                perceptual_type=memory.perceptual_type,
                file_path=memory.file_path,
                file_name=memory.file_name,
                file_ext=memory.file_ext,
                summary=memory.summary,
                meta_data=memory.meta_data,
                created_time=memory.created_time,
            )

    def _resolve_upload_file_url(self, file_info: dict[str, Any]) -> str:
        """Resolve an uploaded attachment through file-service's URL route."""

        return self._file_service.resolve_permanent_url(file_info)

    def _get_file_url(self, file: FileInput) -> str:
        if file.transfer_method == TransferMethod.REMOTE_URL:
            return file.url or ""
        if file.upload_file_id is None:
            raise _FileFailure("本地文件缺少 file_id")
        try:
            return self._file_service.get_permanent_url(file.upload_file_id)
        except FileServiceError as exc:
            raise _FileFailure(str(exc)) from exc

    # ── generation ──────────────────────────────────────────────────────

    def _generate_perceptual_memory(
        self,
        *,
        end_user_id: str,
        memory_config: Any,
        file: FileInput,
        content: str | None,
        persist: bool = True,
    ) -> PerceptualSnapshot | None:
        with self._session_factory() as session:
            if persist:
                end_user = session.scalar(
                    sa.select(EndUser).where(EndUser.id == uuid.UUID(end_user_id))
                )
                if end_user is None:
                    raise _FileFailure(f"end user not found: {end_user_id}")
                workspace = session.scalar(
                    sa.select(Workspace).where(Workspace.id == end_user.workspace_id)
                )
                if workspace is None:
                    raise _FileFailure(f"workspace not found: {end_user.workspace_id}")
                workspace_id = str(workspace.id)
                tenant_id = str(workspace.tenant_id)
            else:
                workspace_id = str(getattr(memory_config, "workspace_id", ""))
                tenant_id = str(getattr(memory_config, "tenant_id", ""))

            model_id = self._model_id_for(file.type, memory_config)
            if not model_id:
                return None
            try:
                model_row = session.get(ModelConfig, uuid.UUID(str(model_id)))
            except (TypeError, ValueError):
                return None
            unavailable = (
                model_row is None
                or not model_row.is_active
                or (
                    tenant_id
                    and not model_row.is_public
                    and str(model_row.tenant_id) != str(tenant_id)
                )
            )
            if not unavailable and model_row is not None:
                model_base = (
                    session.get(ModelBase, model_row.model_id)
                    if model_row.model_id is not None
                    else None
                )
                unavailable = bool(
                    model_base is not None and model_base.is_deprecated
                )
            if unavailable or model_row is None:
                logger.warning(
                    "Perceptual model unavailable: file_type=%s model_id=%s",
                    file.type,
                    model_id,
                )
                return None
            provider = (model_row.provider or "openai").lower()
            modalities = self._input_modalities(model_row)
            model_uuid = model_row.id

        try:
            llm = self._chat_models.chat_model(
                ModelConfigId(model_uuid),
                TenantId(uuid.UUID(tenant_id)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("perceptual model client unavailable: %s", exc)
            return None

        file_messages = self._process_files(
            file=file,
            provider=provider,
            input_modalities=modalities,
            workspace_id=workspace_id,
            tenant_id=tenant_id,
            actor_id=end_user_id,
        )
        if not file_messages:
            logger.warning(
                "Unsupported file type %s, model input modalities: %s",
                file,
                modalities,
            )
            return None
        file_message = file_messages[0]
        from src.prompts.loader import render_prompt

        language = "zh"
        if content:
            try:
                import langid

                language = langid.classify(content)[0]
            except Exception:  # noqa: BLE001
                language = "zh"
        try:
            rendered_system_message = render_prompt(
                "perceptual_summary_system",
                file_type=file.type.value,
                language=language,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to render perceptual summary prompt: %s", exc)
            return None
        messages = [
            {
                "role": "system",
                "content": [{"type": "text", "text": rendered_system_message}],
            },
            {
                "role": "user",
                "content": [
                    file_message,
                    {"type": "text", "text": "Generate a summary of the file's content"},
                ],
            },
        ]
        try:
            result = llm.invoke(messages)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to generate perceptual memory: %s", exc)
            return None
        final_output = ""
        result_content = getattr(result, "content", result)
        if isinstance(result_content, list):
            for item in result_content:
                if isinstance(item, dict):
                    final_output += str(item.get("text", ""))
                elif isinstance(item, str):
                    final_output += item
        elif isinstance(result_content, dict):
            final_output += str(result_content.get("text", ""))
        elif isinstance(result_content, str):
            final_output = result_content
        else:
            raise ValueError(f"Unexcept Model Output Type: {type(result_content)}")
        parsed = json_repair.repair_json(final_output, return_objects=True)
        if not isinstance(parsed, dict):
            raise ValueError("perceptual summary is not a JSON object")

        filename = file.name or ""
        if not filename and file.url:
            filename = unquote(os.path.basename(urlparse(file.url).path))
        if not filename:
            filename = f"attachment_{file.upload_file_id or uuid.uuid4()}"
        file_ext = os.path.splitext(filename)[1]
        if not file_ext:
            if file.type == FileType.AUDIO:
                file_ext = ".mp3"
            elif file.type == FileType.VIDEO:
                file_ext = ".mp4"
            elif file.type == FileType.DOCUMENT:
                file_ext = ".txt"
            elif file.type == FileType.IMAGE:
                file_ext = ".jpg"
            filename += file_ext
        file_path = file.url or ""
        file_content = {
            "keywords": parsed.get("keywords", []),
            "topic": parsed.get("topic"),
            "domain": parsed.get("domain"),
        }
        if file.type in (FileType.IMAGE, FileType.VIDEO):
            file_modalities = {"scene": parsed.get("scene", [])}
        elif file.type == FileType.DOCUMENT:
            file_modalities = {
                "section_count": parsed.get("section_count", 0),
                "title": parsed.get("title", ""),
                "first_line": parsed.get("first_line", ""),
            }
        else:
            file_modalities = {"speaker_count": parsed.get("speaker_count", 0)}
        perceptual_type = PerceptualType.trans_from_file_type(file.type)
        if not persist:
            return PerceptualSnapshot(
                id=None,
                end_user_id=end_user_id,
                perceptual_type=perceptual_type,
                file_path=file_path,
                file_name=filename,
                file_ext=file_ext,
                summary=parsed.get("summary", ""),
                meta_data={"content": file_content, "modalities": file_modalities},
                created_time=None,
            )
        with self._session_factory() as session:
            memory = MemoryPerceptualModel(
                end_user_id=uuid.UUID(end_user_id),
                perceptual_type=int(perceptual_type),
                storage_service=1,
                file_path=file_path,
                file_name=filename,
                file_ext=file_ext,
                summary=parsed.get("summary", ""),
                meta_data={"content": file_content, "modalities": file_modalities},
                created_time=datetime.now(UTC).replace(tzinfo=None),
            )
            session.add(memory)
            session.flush()
            snapshot = PerceptualSnapshot(
                id=memory.id,
                end_user_id=end_user_id,
                perceptual_type=memory.perceptual_type,
                file_path=memory.file_path,
                file_name=memory.file_name,
                file_ext=memory.file_ext,
                summary=memory.summary,
                meta_data=memory.meta_data,
                created_time=memory.created_time,
            )
            session.commit()
        return snapshot

    @staticmethod
    def _model_id_for(file_type: FileType, memory_config: Any) -> str | None:
        if file_type == FileType.AUDIO:
            return getattr(memory_config, "audio_model_id", None)
        if file_type == FileType.VIDEO:
            return getattr(memory_config, "video_model_id", None)
        if file_type == FileType.DOCUMENT:
            return getattr(memory_config, "llm_model_id", None)
        if file_type == FileType.IMAGE:
            return getattr(memory_config, "vision_model_id", None)
        return None

    @staticmethod
    def _input_modalities(model_row: ModelConfig) -> list[str]:
        from redbear_model import ModelProfile

        config = getattr(model_row, "config", None)
        members: tuple[Any, ...] = ()
        if isinstance(config, dict) and getattr(model_row, "provider", None) == "composite":
            from redbear_model import CompositeMember

            parsed_members = []
            for member in config.get("members", []) or []:
                if isinstance(member, dict):
                    provider = member.get("provider")
                    model_name = member.get("model_name") or member.get("model")
                    if provider and model_name:
                        parsed_members.append(
                            CompositeMember(
                                provider=str(provider), model_name=str(model_name)
                            )
                        )
            members = tuple(parsed_members)
        profile = ModelProfile.from_stored_fields(
            model_id=model_row.id,
            tenant_id=model_row.tenant_id,
            type=model_row.type,
            provider=model_row.provider,
            input_modalities=list(model_row.input_modalities or []),
            output_modalities=list(model_row.output_modalities or []),
            features=list(model_row.features or []),
            capabilities=list(model_row.capability or []),
            is_omni=bool(model_row.is_omni),
            members=members,
        )
        return [str(item.value) for item in profile.input_modalities]

    # ── file processing (API MultimodalService.process_files) ───────────

    def _process_files(
        self,
        *,
        file: FileInput,
        provider: str,
        input_modalities: list[str],
        workspace_id: str,
        tenant_id: str,
        actor_id: str,
        include_processing_errors: bool = True,
    ) -> list[dict[str, Any]]:
        inline_limits = dict(_DEFAULT_INLINE_MAX_SIZE)
        present = [inline_limits[file.type]] if file.type in inline_limits else []
        inline_total_limit = max(present, default=0) * 2
        inline_payload_size = 0
        result: list[dict[str, Any]] = []

        if self._requires_inline_bearer(file):
            if file.type == FileType.VIDEO:
                if "video" in input_modalities:
                    if not file.url and file.upload_file_id:
                        file.url = self._get_video_url(
                            file,
                            tenant_id=tenant_id,
                            workspace_id=workspace_id,
                            actor_id=actor_id,
                        )
                        if not file.url:
                            file.upload_file_id = None
                    if file.url:
                        ok, content = self._process_video(
                            file, _strategy_for(provider, file)
                        )
                        if ok or include_processing_errors:
                            result.append(content)
                    elif include_processing_errors:
                        result.append(
                            {"type": "text", "text": _VIDEO_UNAVAILABLE_HINT}
                        )
                else:
                    logger.warning("不支持的文件类型: %s", file.type)
                return result
            try:
                inline_size = self._hydrate_local_file(
                    file,
                    workspace_id,
                    tenant_id,
                    actor_id=actor_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("附件内联读取失败，已降级: %s", exc)
                if include_processing_errors:
                    result.append({"type": "text", "text": f"[文件处理失败: {exc}]"})
                return result
            if file.type in (FileType.IMAGE, FileType.AUDIO):
                limit = inline_limits.get(file.type)
                if limit is not None and inline_size > limit:
                    label = _FILE_TYPE_LABELS.get(file.type, "文件")
                    if include_processing_errors:
                        result.append(
                            {
                                "type": "text",
                                "text": (
                                    f"[{label}超过单文件大小限制 {limit // (1024 * 1024)}MB，"
                                    "未发送给模型，请压缩或拆分后重试]"
                                ),
                            }
                        )
                    return result
                if limit is not None and inline_payload_size + inline_size > inline_total_limit:
                    if include_processing_errors:
                        result.append(
                            {
                                "type": "text",
                                "text": (
                                    "[本次请求附件总大小超限，该文件未发送给模型，"
                                    "请减少附件后重试]"
                                ),
                            }
                        )
                    return result
                inline_payload_size += inline_size
        elif not file.url:
            file.url = self._get_file_url(file)

        strategy = _strategy_for(provider, file)
        try:
            if file.type == FileType.IMAGE and "image" in input_modalities:
                ok, content = self._process_image(file, strategy)
                if ok or include_processing_errors:
                    result.append(content)
            elif file.type == FileType.DOCUMENT:
                ok, content = self._process_document(
                    file, strategy, self._requires_inline_bearer(file)
                )
                if not ok and not include_processing_errors:
                    return result
                result.append(content)
            elif file.type == FileType.AUDIO and "audio" in input_modalities:
                ok, content = self._process_audio(file, strategy)
                if ok or include_processing_errors:
                    result.append(content)
            elif file.type == FileType.VIDEO and "video" in input_modalities:
                ok, content = self._process_video(file, strategy)
                if ok or include_processing_errors:
                    result.append(content)
            else:
                logger.warning("不支持的文件类型: %s", file.type)
        except Exception as exc:  # noqa: BLE001
            if include_processing_errors:
                result.append({"type": "text", "text": f"[文件处理失败: {exc}]"})
        return result

    def _requires_inline_bearer(self, file: FileInput) -> bool:
        if file.transfer_method == TransferMethod.LOCAL_FILE:
            return True
        if not file.url:
            return False
        if self._built_permanent_file_id(file.url):
            return True
        return bool(file.upload_file_id) and self._model_cannot_reach_url(file.url)

    def _built_permanent_file_id(self, url: Any) -> str | None:
        if not isinstance(url, str):
            return None
        normalized_url = url.split("?", 1)[0]
        prefix = (
            f"{self._settings.file_local_server_url.rstrip('/')}{_PERPETUAL_MARKER}"
        )
        if not normalized_url.startswith(prefix):
            return None
        candidate = normalized_url[len(prefix) :].strip("/")
        try:
            return str(uuid.UUID(candidate))
        except (TypeError, ValueError):
            return None

    def _model_cannot_reach_url(self, url: Any) -> bool:
        if not isinstance(url, str) or not url.strip():
            return True
        host = urlparse(url.strip()).hostname
        if not host:
            return True
        host = host.strip("[]").lower()
        if host == "localhost" or host.endswith(".localhost"):
            return True
        own_host = urlparse(self._settings.file_local_server_url or "").hostname
        if own_host and host == own_host.strip("[]").lower():
            return True
        try:
            parsed_ip = ip_address(host)
        except ValueError:
            return False
        return bool(
            parsed_ip.is_loopback
            or parsed_ip.is_private
            or parsed_ip.is_link_local
            or parsed_ip.is_reserved
            or parsed_ip.is_unspecified
        )

    def _get_video_url(
        self,
        file: FileInput,
        *,
        tenant_id: str,
        workspace_id: str,
        actor_id: str,
    ) -> str | None:
        if file.upload_file_id is None:
            return file.url
        try:
            metadata = self._file_service.get_metadata(
                file.upload_file_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
            )
            if metadata.get("status") != "completed":
                raise _FileFailure("文件不存在、未完成或无权访问")
            return self._file_service.get_direct_url(
                file.upload_file_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                expires=86400,
            )
        except FileServiceError as exc:
            if exc.status_code == 404:
                raise _FileFailure("文件不存在、未完成或无权访问") from exc
            logger.warning("video URL resolution failed: %s", exc)
            return None

    def _hydrate_local_file(
        self,
        file: FileInput,
        workspace_id: str,
        tenant_id: str,
        *,
        actor_id: str,
    ) -> int:
        existing = file.get_content()
        if existing is not None:
            if len(existing) > self._settings.max_file_size:
                raise _FileFailure("文件大小不在允许范围内")
            return len(existing)
        if file.upload_file_id:
            try:
                metadata = self._file_service.get_metadata(
                    file.upload_file_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                )
            except FileServiceError as exc:
                if exc.status_code == 404:
                    raise _FileFailure("文件不存在、未完成或无权访问") from exc
                raise _FileFailure("文件读取失败") from exc
            if metadata.get("status") != "completed":
                raise _FileFailure("文件不存在、未完成或无权访问")
            file_size = int(metadata.get("file_size") or 0)
            if file_size <= 0 or file_size > self._settings.max_file_size:
                raise _FileFailure("文件大小不在允许范围内")
            try:
                content = self._file_service.download(
                    file.upload_file_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                )
            except FileServiceError as exc:
                if exc.status_code == 404:
                    raise _FileFailure("文件不存在、未完成或无权访问") from exc
                raise _FileFailure("文件读取失败") from exc
            if len(content) != file_size:
                raise _FileFailure("文件读取失败")
            if not content:
                raise _FileFailure("文件读取失败")
            file.set_content(content)
            file.name = metadata.get("file_name")
            file.file_type = _detect_media_type(
                content,
                str(metadata.get("content_type") or file.file_type or ""),
                "application/octet-stream",
            )
            file.size = file_size
            return file_size
        file_id_raw = self._built_permanent_file_id(file.url)
        if file_id_raw is None:
            raise _FileFailure("附件 URL 模型侧不可达且无法定位文件")
        try:
            content = self._file_service.download(
                uuid.UUID(file_id_raw),
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
            )
        except FileServiceError as exc:
            if exc.status_code == 404:
                raise _FileFailure("文件不存在、未完成或无权访问") from exc
            raise _FileFailure("文件读取失败") from exc
        except ValueError as exc:
            raise _FileFailure("文件读取失败") from exc
        if not content or len(content) > self._settings.max_file_size:
            raise _FileFailure("文件大小不在允许范围内")
        file.set_content(content)
        return len(content)

    def _process_image(
        self, file: FileInput, strategy: Any
    ) -> tuple[bool, dict[str, Any]]:
        try:
            return strategy.format_image(file.url, content=file.get_content())
        except Exception as exc:  # noqa: BLE001
            return False, {"type": "text", "text": f"[图片处理失败: {exc}]"}

    def _process_document(
        self, file: FileInput, strategy: Any, requires_inline: bool
    ) -> tuple[bool, dict[str, Any]]:
        text = self._extract_document_text(file)
        if not requires_inline:
            return True, {
                "type": "text",
                "text": f'<document url="{file.url}">\n{text}\n</document>',
            }
        return strategy.format_document(file.name or "unknown", text)

    def _process_audio(
        self, file: FileInput, strategy: Any
    ) -> tuple[bool, dict[str, Any]]:
        try:
            return strategy.format_audio(
                file.file_type or "", file.url, file.get_content()
            )
        except Exception as exc:  # noqa: BLE001
            return False, {"type": "text", "text": f"[音频处理失败: {exc}]"}

    def _process_video(
        self, file: FileInput, strategy: Any
    ) -> tuple[bool, dict[str, Any]]:
        try:
            return strategy.format_video(file.url, content=file.get_content())
        except Exception as exc:  # noqa: BLE001
            return False, {"type": "text", "text": f"[视频处理失败: {exc}]"}

    # ── document text extraction ────────────────────────────────────────

    def _extract_document_text(self, file: FileInput) -> str:
        try:
            raw = file.get_content()
            if not raw:
                with httpx.Client(timeout=30.0, trust_env=False) as client:
                    response = client.get(file.url, follow_redirects=True)
                    response.raise_for_status()
                    raw = response.content
                    file.set_content(raw)
            mime = magic.from_buffer(raw, mime=True)
            if mime in _TEXT_MIME:
                return self._decode_text_safe(raw)
            if mime in _PDF_MIME:
                return self._extract_pdf_text(raw)
            if self._is_word_file(raw, mime):
                return self._extract_word_text(raw)
            if self._is_excel_file(raw, mime):
                return self._extract_xlsx_text(raw)
            if mime in _CSV_MIME:
                return self._extract_csv_text(raw)
            if mime in _JSON_MIME:
                return self._extract_json_text(raw)
            return f"[Unsupported file type: {mime}]"
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to load file. - %s", exc)
            return "[Failed to load file.]"

    @staticmethod
    def _decode_text_safe(raw: bytes) -> str:
        if not raw:
            return ""
        encoding = "utf-8"
        try:
            import chardet

            detected = chardet.detect(raw)
            if detected.get("encoding"):
                encoding = str(detected["encoding"]).lower()
        except Exception:  # noqa: BLE001
            pass
        for candidate in [encoding, "utf-8", "gbk", "gb18030", "gb2312", "ascii"]:
            try:
                return _sanitize_text(raw.decode(candidate))
            except (UnicodeDecodeError, LookupError):
                continue
        return _sanitize_text(raw.decode("utf-8", errors="replace"))

    @staticmethod
    def _extract_pdf_text(raw: bytes) -> str:
        try:
            import PyPDF2

            reader = PyPDF2.PdfReader(io.BytesIO(raw))
            return "\n".join(page.extract_text() for page in reader.pages)
        except Exception as exc:  # noqa: BLE001
            return f"[PDF 提取失败: {exc}]"

    def _is_word_file(self, raw: bytes, mime: str) -> bool:
        if mime == "application/msword":
            return True
        if raw[:4] == b"PK\x03\x04":
            try:
                with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                    return "word/document.xml" in zf.namelist()
            except Exception:  # noqa: BLE001
                pass
        return False

    @staticmethod
    def _extract_word_text(raw: bytes) -> str:
        if raw[:2] == b"PK":
            try:
                from docx import Document

                doc = Document(io.BytesIO(raw))
                lines = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
                for table in doc.tables:
                    for row in table.rows:
                        for cell in row.cells:
                            text = cell.text.strip()
                            if text:
                                lines.append(text)
                return "\n".join(lines).strip() or "[docx 文件无文本内容]"
            except Exception as exc:  # noqa: BLE001
                return f"[docx 提取失败: {exc}]"
        try:
            import olefile

            ole = olefile.OleFileIO(io.BytesIO(raw))
            word_stream = ole.openstream("WordDocument").read()
            fib_flags = struct.unpack_from("<H", word_stream, 0xA)[0]
            table_name = "1Table" if (fib_flags & 0x0200) else "0Table"
            table_stream = ole.openstream(table_name).read()
            fc_clx, lcb_clx = struct.unpack_from("<II", word_stream, 0x1A2)
            clx = table_stream[fc_clx : fc_clx + lcb_clx]
            i, plc_pcd = 0, None
            while i < len(clx):
                clxt = clx[i]
                if clxt == 0x01:
                    i += 3 + struct.unpack_from("<H", clx, i + 1)[0]
                elif clxt == 0x02:
                    cb = struct.unpack_from("<I", clx, i + 1)[0]
                    plc_pcd = clx[i + 5 : i + 5 + cb]
                    break
                else:
                    break
            if plc_pcd is None:
                raise ValueError("PlcPcd not found")
            n_pieces = (len(plc_pcd) - 4) // 12
            cp_array = [
                struct.unpack_from("<I", plc_pcd, k * 4)[0]
                for k in range(n_pieces + 1)
            ]
            parts = []
            for k in range(n_pieces):
                fc_value = struct.unpack_from(
                    "<I", plc_pcd, (n_pieces + 1) * 4 + k * 8 + 2
                )[0]
                is_ansi = bool(fc_value & 0x40000000)
                fc = fc_value & 0x3FFFFFFF
                char_count = cp_array[k + 1] - cp_array[k]
                if is_ansi:
                    parts.append(
                        word_stream[fc : fc + char_count].decode(
                            "cp1252", errors="replace"
                        )
                    )
                else:
                    parts.append(
                        word_stream[fc : fc + char_count * 2].decode(
                            "utf-16-le", errors="replace"
                        )
                    )
            ole.close()
            return re.sub(r"[\x00-\x1f\x7f]", "", "".join(parts)).strip()
        except Exception as exc:  # noqa: BLE001
            return f"[doc 提取失败: {exc}]"

    def _is_excel_file(self, raw: bytes, mime: str) -> bool:
        if mime == "application/vnd.ms-excel":
            return True
        if raw[:4] == b"PK\x03\x04":
            try:
                with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                    return "xl/workbook.xml" in zf.namelist()
            except Exception:  # noqa: BLE001
                pass
        return False

    @staticmethod
    def _extract_xlsx_text(raw: bytes) -> str:
        if raw[:2] == b"PK":
            try:
                import openpyxl

                wb = openpyxl.load_workbook(
                    io.BytesIO(raw), read_only=True, data_only=True
                )
                parts: list[str] = []
                for sheet in wb.worksheets:
                    parts.append(f"[Sheet: {sheet.title}]")
                    for row in sheet.iter_rows(values_only=True):
                        parts.append(
                            "\t".join("" if v is None else str(v) for v in row)
                        )
                return "\n".join(parts)
            except Exception as exc:  # noqa: BLE001
                return f"[xlsx 提取失败: {exc}]"
        try:
            import xlrd

            wb = xlrd.open_workbook(file_contents=raw)
            parts = []
            for sheet in wb.sheets():
                parts.append(f"[Sheet: {sheet.name}]")
                for row_idx in range(sheet.nrows):
                    parts.append(
                        "\t".join(
                            str(sheet.cell_value(row_idx, col))
                            for col in range(sheet.ncols)
                        )
                    )
            return "\n".join(parts)
        except Exception as exc:  # noqa: BLE001
            return f"[xls 提取失败: {exc}]"

    def _extract_csv_text(self, raw: bytes) -> str:
        try:
            text = self._decode_text_safe(raw)
            reader = csv.reader(io.StringIO(text))
            return "\n".join("\t".join(row) for row in reader)
        except Exception as exc:  # noqa: BLE001
            return f"[CSV 提取失败: {exc}]"

    def _extract_json_text(self, raw: bytes) -> str:
        try:
            text = self._decode_text_safe(raw)
            data = json.loads(text)
            return json.dumps(data, ensure_ascii=False, indent=2)
        except Exception as exc:  # noqa: BLE001
            return f"[JSON 提取失败: {exc}]"


__all__ = ["GraphFilePreprocessor"]