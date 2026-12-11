"""
多模态文件处理服务

处理图片、文档等多模态文件，转换为 LLM 可用的格式

支持的 Provider:
- DashScope (通义千问): OpenAI 兼容模式内容格式（image_url / video_url / input_audio）
- Bedrock/Anthropic: 仅支持 base64 格式
- OpenAI: 支持 URL 和 base64 格式
"""

import base64
import csv
import io
import json
import re
import struct
import uuid
import zipfile
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlparse

import chardet
import httpx
import magic
import olefile
import openpyxl
from docx import Document
from pypdf import PdfReader
from redbear_model.contracts import Modality

from src.bootstrap import get_settings
from src.common.errors import BizCode, ProfileError
from src.common.text_sanitize import sanitize_text
from src.common.observability.logging import get_logger
from src.infrastructure.file_service import FileServiceError
from mem_storage import LocalStorage
from src.services.file_content_service import extract_permanent_file_id
from src.schemas.memory_storage import FileInput, FileType, FileUploadConfig, TransferMethod

logger = get_logger("business")

TEXT_MIME = ["text/plain", "text/x-markdown"]
PDF_MIME = ["application/pdf"]
DOC_MIME = [
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
]
XLSX_MIME = [
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel",
]
CSV_MIME = ["text/csv", "application/csv"]
JSON_MIME = ["application/json"]

OPENAI_AUDIO_FORMAT_ALIASES = {
    "mpeg": "mp3",
    "x-mpeg": "mp3",
    "x-wav": "wav",
    "wave": "wav",
    "x-m4a": "m4a",
    "oga": "ogg",
}


def _detect_media_type(content: bytes, declared_type: str | None, fallback: str) -> str:
    """优先根据内容识别 MIME 类型，并在识别失败时使用受控回退值。"""
    try:
        detected_type = magic.from_buffer(content, mime=True)
    except Exception:
        detected_type = None

    if detected_type and detected_type != "application/octet-stream":
        return detected_type.split(";", 1)[0].strip()
    if declared_type:
        return declared_type.split(";", 1)[0].strip()
    return fallback


def _build_data_url(content: bytes, declared_type: str | None, fallback: str) -> str:
    """构造模型 API 支持的 RFC 2397 Data URL。"""
    media_type = _detect_media_type(content, declared_type, fallback)
    encoded_content = base64.b64encode(content).decode("utf-8")
    return f"data:{media_type};base64,{encoded_content}"


def _build_audio_data_url(content: bytes) -> str:
    """构造 DashScope/OpenAI 音频输入兼容的 Data URL。"""
    encoded_content = base64.b64encode(content).decode("utf-8")
    return f"data:;base64,{encoded_content}"


MAX_HISTORY_FILE_TEXT_CHARS = 100_000

# 模型侧不可达的附件需编码成 Base64/Data URL 内联出站。单文件上限必须与应用
# 文件上传配置（FileUploadConfig 各类型 *_max_size_mb）保持一致，否则用户能
# 上传成功的附件会在模型侧被静默丢弃；未显式传入配置的调用方（记忆/工作流）
# 直接沿用 FileUploadConfig 的默认值，保证只有一个数据源。
_DEFAULT_UPLOAD_CONFIG = FileUploadConfig()
DEFAULT_INLINE_MAX_SIZE: dict[str, int] = {
    FileType.IMAGE: _DEFAULT_UPLOAD_CONFIG.image_max_size_mb * 1024 * 1024,
    FileType.AUDIO: _DEFAULT_UPLOAD_CONFIG.audio_max_size_mb * 1024 * 1024,
}
# 单请求内联总量按本次涉及类型的单文件上限之和派生，避免多个大附件同时编码
# 造成内存峰值，不单独暴露配置项。
_FILE_TYPE_LABELS = {
    FileType.IMAGE: "图片",
    FileType.AUDIO: "音频",
    FileType.VIDEO: "视频",
    FileType.DOCUMENT: "文档",
}

# 视频出站失败占位文案：面向私有化部署的管理员，保留可操作的技术线索；
# 普通用户看到后也应能联系到管理员处理。
_VIDEO_UNAVAILABLE_HINT = (
    "[视频发送失败：存储地址模型侧不可达（本地存储或内网地址）。"
    "管理员请将对象存储（OSS/S3/MinIO）配置为公网可达后重试，"
    "或接入 provider Files API 支持本地存储视频。]"
)


def _resolve_inline_limits(config: dict[str, Any] | None) -> dict[str, int]:
    """从应用 file_upload 配置解析各类型内联单文件上限（原始字节）。"""
    limits = dict(DEFAULT_INLINE_MAX_SIZE)
    if isinstance(config, dict):
        mapping = (
            (FileType.IMAGE, "image_max_size_mb"),
            (FileType.AUDIO, "audio_max_size_mb"),
        )
        for file_type, config_key in mapping:
            value = config.get(config_key)
            if value:
                limits[file_type] = int(float(value) * 1024 * 1024)
    return limits


def serialize_file_reference(
    file: FileInput,
    *,
    name: str | None = None,
    size: int | None = None,
) -> dict[str, Any]:
    """将附件序列化为可安全持久化、可重新水合的引用。"""
    is_local = file.transfer_method == TransferMethod.LOCAL_FILE
    return {
        "type": file.type,
        "transfer_method": file.transfer_method.value,
        "upload_file_id": str(file.upload_file_id) if is_local and file.upload_file_id else None,
        # 私有 URL 不能写入消息元数据；本地文件必须由 ID 重新做权限校验后读取。
        "url": None if is_local else file.url,
        "name": name if name is not None else file.name,
        "size": size if size is not None else file.size,
        "file_type": file.file_type,
    }


def _built_permanent_file_id(url: Any, *, any_host: bool = False) -> str | None:
    """识别本服务自铸的永久下载 URL，并取出其中的文件 ID。

    判定实现已抽到公共文件内容服务（file_content_service.extract_permanent_file_id），
    与知识库图片检索等消费点共用同一套口径，避免私有化部署下"URL 是否属于本服务"
    的判断在各处慢慢分叉。
    """
    return extract_permanent_file_id(url, trust_any_host=any_host)


def _model_cannot_reach_url(url: Any) -> bool:
    """判断模型服务端能否访问该 URL。

    仅按主机名/字面量 IP 判定，不做 DNS 解析：缺省主机名、localhost、回环、
    私有网段、链路本地/保留地址，以及本平台自身域名（FILE_LOCAL_SERVER_URL
    指向 localhost 或内网）都视为模型不可达，此时附件必须改以内联字节出站。
    公网域名或公网 IP 视为可达，保留原生 URL 直传能力。
    """
    if not isinstance(url, str) or not url.strip():
        return True

    host = urlparse(url.strip()).hostname
    if not host:
        return True

    host = host.strip("[]").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True

    own_host = urlparse(get_settings().file_local_server_url or "").hostname
    if own_host and host == own_host.strip("[]").lower():
        return True

    try:
        parsed_ip = ip_address(host)
    except ValueError:
        # 域名不做解析：解析结果随部署环境变化，公网域名按可达处理。
        return False

    return bool(
        parsed_ip.is_loopback
        or parsed_ip.is_private
        or parsed_ip.is_link_local
        or parsed_ip.is_reserved
        or parsed_ip.is_unspecified
    )


def _requires_inline_bearer(file: FileInput) -> bool:
    """判断该附件是否必须由本服务读取字节后随请求出站。

    命中任一条件即内联：
    1. 显式 local_file 附件；
    2. URL 是本服务自铸的永久下载地址（无论 transfer_method 标注成什么）；
    3. URL 模型侧不可达（内网/回环），且持文件 ID 可绕过 HTTP 自取字节。
    """
    if file.transfer_method == TransferMethod.LOCAL_FILE:
        return True
    if not file.url:
        return False
    if _built_permanent_file_id(file.url):
        return True
    return bool(file.upload_file_id) and _model_cannot_reach_url(file.url)


def deserialize_file_reference(reference: dict[str, Any]) -> FileInput:
    """从当前或旧版消息元数据恢复 FileInput，且不将私有 URL 作为远程文件使用。"""
    url = reference.get("url")
    upload_file_id = reference.get("upload_file_id")
    transfer_method_value = reference.get("transfer_method")

    try:
        transfer_method = TransferMethod(transfer_method_value) if transfer_method_value else None
    except ValueError:
        transfer_method = None

    if transfer_method is None:
        if upload_file_id:
            transfer_method = TransferMethod.LOCAL_FILE
        else:
            legacy_file_id = _built_permanent_file_id(url, any_host=True)
            if legacy_file_id:
                upload_file_id = legacy_file_id
                transfer_method = TransferMethod.LOCAL_FILE
            else:
                transfer_method = TransferMethod.REMOTE_URL

    payload: dict[str, Any] = {
        "type": reference.get("type", FileType.DOCUMENT),
        "transfer_method": transfer_method,
        "file_type": reference.get("file_type"),
        "name": reference.get("name"),
        "size": reference.get("size"),
    }
    if transfer_method == TransferMethod.LOCAL_FILE:
        payload["upload_file_id"] = upload_file_id
    else:
        payload["url"] = url
    return FileInput(**payload)


def sanitize_processed_files_for_history(
    processed_files: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """移除内联二进制内容，并保留有界文本或附件存在提示。"""

    def is_data_url(value: Any) -> bool:
        return isinstance(value, str) and value.startswith("data:")

    def binary_history_projection(part: dict[str, Any]) -> dict[str, Any]:
        source = part.get("source")
        if (
            isinstance(source, dict)
            and source.get("type") == "base64"
            and source.get("media_type") == "text/plain"
        ):
            try:
                text = base64.b64decode(source.get("data", "")).decode("utf-8", errors="replace")
                return {"type": "text", "text": text[:MAX_HISTORY_FILE_TEXT_CHARS]}
            except (TypeError, ValueError):
                pass

        part_type = str(part.get("type") or "附件")
        return {
            "type": "text",
            "text": f"[{part_type} 附件已在原始请求中处理；二进制内容未保存到会话历史]",
        }

    sanitized_files: list[dict[str, Any]] = []
    inline_binary_count = 0
    for part in processed_files:
        if not isinstance(part, dict):
            continue

        source = part.get("source")
        input_audio = part.get("input_audio")
        image_url = part.get("image_url")
        audio_url = part.get("audio_url")
        video_url = part.get("video_url")
        contains_inline_binary = (
            (isinstance(source, dict) and source.get("type") == "base64")
            or (isinstance(input_audio, dict) and is_data_url(input_audio.get("data")))
            or (isinstance(image_url, dict) and is_data_url(image_url.get("url")))
            or (isinstance(audio_url, dict) and is_data_url(audio_url.get("url")))
            or (isinstance(video_url, dict) and is_data_url(video_url.get("url")))
            or is_data_url(part.get("image"))
            or is_data_url(part.get("audio"))
            or is_data_url(part.get("video"))
        )

        if contains_inline_binary:
            inline_binary_count += 1
            sanitized_files.append(binary_history_projection(part))
        else:
            sanitized_files.append(part)

    if inline_binary_count:
        logger.info("已从会话历史移除 %s 个内联附件内容", inline_binary_count)
    return sanitized_files


class MultimodalFormatStrategy(ABC):
    """多模态格式策略基类"""

    def __init__(self, file: FileInput):
        self.file = file

    @abstractmethod
    async def format_image(
        self, url: str | None, content: bytes | None = None
    ) -> tuple[bool, dict[str, Any]]:
        """格式化图片"""
        pass

    @abstractmethod
    async def format_document(self, file_name: str, text: str) -> tuple[bool, dict[str, Any]]:
        """格式化文档"""
        pass

    @abstractmethod
    async def format_audio(
        self,
        file_type: str,
        url: str | None,
        content: bytes | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """格式化音频"""
        pass

    @abstractmethod
    async def format_video(
        self, url: str | None, content: bytes | None = None
    ) -> tuple[bool, dict[str, Any]]:
        """格式化视频"""
        pass


class BedrockFormatStrategy(MultimodalFormatStrategy):
    """Bedrock/Anthropic 策略"""

    async def format_image(
        self, url: str | None, content: bytes | None = None
    ) -> tuple[bool, dict[str, Any]]:
        """
        Bedrock/Anthropic 格式: base64 编码
        {"type": "image", "source": {"type": "base64", "media_type": "...", "data": "..."}}
        """
        if content is None:
            if not url:
                return False, {"type": "text", "text": "[图片文件缺少可用内容]"}
            logger.info(f"下载并编码图片: {url}")
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(url, follow_redirects=True)
                response.raise_for_status()
                content = response.content
                self.file.set_content(content)

        media_type = _detect_media_type(content, self.file.file_type, "image/jpeg")
        if not media_type.startswith("image/"):
            media_type = "image/jpeg"
        base64_data = base64.b64encode(content).decode("utf-8")

        logger.info(f"图片编码完成: media_type={media_type}, size={len(base64_data)}")

        return True, {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": base64_data,
            },
        }

    async def format_document(self, file_name: str, text: str) -> tuple[bool, dict[str, Any]]:
        """Bedrock/Anthropic 文档格式（需要 base64 编码）"""
        text = f"文档内容：\n{text}\n"
        text_bytes = text.encode("utf-8")
        base64_text = base64.b64encode(text_bytes).decode("utf-8")

        return True, {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": "text/plain",
                "data": base64_text,
            },
        }

    async def format_audio(
        self,
        file_type: str,
        url: str | None,
        content: bytes | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Bedrock/Anthropic 不支持原生音频。"""
        return False, {
            "type": "text",
            "text": "[音频文件：当前 provider 不支持原生音频]",
        }

    async def format_video(
        self, url: str | None, content: bytes | None = None
    ) -> tuple[bool, dict[str, Any]]:
        """Bedrock/Anthropic 视频格式"""
        return False, {
            "type": "text",
            "text": "[视频文件：当前 provider 暂不支持]",
        }


class OpenAIFormatStrategy(MultimodalFormatStrategy):
    """OpenAI 兼容策略"""

    async def format_image(
        self, url: str | None, content: bytes | None = None
    ) -> tuple[bool, dict[str, Any]]:
        """本地图片使用 Data URL，避免模型侧回拉内网 URL。"""
        image_source = (
            _build_data_url(content, self.file.file_type, "image/jpeg")
            if content is not None
            else url
        )
        if not image_source:
            return False, {"type": "text", "text": "[图片文件缺少可用内容]"}
        return True, {
            "type": "image_url",
            "image_url": {
                "url": image_source,
            },
        }

    async def format_document(self, file_name: str, text: str) -> tuple[bool, dict[str, Any]]:
        """OpenAI 文档格式"""
        return True, {
            "type": "text",
            "text": f'<document name="{file_name}">\n文档内容：\n{text}\n</document>',
        }

    async def format_audio(
        self,
        file_type: str,
        url: str | None,
        content: bytes | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """OpenAI 音频格式。"""
        try:
            audio_data = content
            if audio_data is None:
                if not url:
                    raise ValueError("音频文件缺少可用内容")
                async with httpx.AsyncClient(timeout=30.0) as client:
                    response = await client.get(url, follow_redirects=True)
                    response.raise_for_status()
                    audio_data = response.content
                    self.file.set_content(audio_data)

            file_ext = file_type.split("/")[-1] if file_type and "/" in file_type else None
            if not file_ext:
                content_type = _detect_media_type(audio_data, self.file.file_type, "audio/wav")
                file_ext = (
                    content_type.split("/")[-1].split(";", 1)[0].strip()
                    if "/" in content_type
                    else None
                )
            if not file_ext and url:
                file_ext = url.split("?", 1)[0].rsplit(".", 1)[-1].lower() or None
            file_ext = "wav" if not file_ext else file_ext.lower()
            file_ext = OPENAI_AUDIO_FORMAT_ALIASES.get(file_ext, file_ext)

            return True, {
                "type": "input_audio",
                "input_audio": {
                    "data": _build_audio_data_url(audio_data),
                    "format": file_ext,
                },
            }
        except httpx.HTTPError as exc:
            logger.error("Failed to fetch audio: %s", type(exc).__name__)
            return False, {"type": "text", "text": "[Failed to download audio.]"}
        except Exception as e:
            logger.error(f"下载音频失败: {e}")
            return False, {
                "type": "text",
                "text": f"[音频处理失败: {str(e)}]",
            }

    async def format_video(
        self, url: str | None, content: bytes | None = None
    ) -> tuple[bool, dict[str, Any]]:
        """OpenAI 视频格式，视频以 video_url 方式出站。"""
        if content is not None:
            return False, {
                "type": "text",
                "text": "[视频处理失败：当前接口仅支持以 URL 方式发送视频]",
            }
        if not url:
            return False, {"type": "text", "text": "[视频文件缺少可用 URL]"}
        return True, {
            "type": "video_url",
            "video_url": {
                "url": url,
            },
        }


# Provider 到策略的映射
PROVIDER_STRATEGIES = {
    "dashscope": OpenAIFormatStrategy,
    "bedrock": BedrockFormatStrategy,
    "anthropic": BedrockFormatStrategy,
    "openai": OpenAIFormatStrategy,
    "volcano": OpenAIFormatStrategy,
    "speedbear": OpenAIFormatStrategy,
    "gpustack": OpenAIFormatStrategy,
}


class MultimodalService:
    """
    Service for handling multimodal file processing.

    Attributes:
        model_view (ModelInfo | None): 非解密运行时模型视图（G4a：不再持有凭据）。
        provider (str): Name of the model provider.
        input_modalities (list): Input modality configuration of the model.
    """

    def __init__(
        self,
        model_view=None,
        *,
        attachment_storage,
        download_attachment: Callable[[uuid.UUID], Awaitable[bytes]],
        get_attachment_metadata: Callable[[uuid.UUID], Awaitable[dict[str, Any]]],
        get_attachment_url: Callable[..., Awaitable[str]],
    ):
        self.attachment_storage = attachment_storage
        self.download_attachment = download_attachment
        self.get_attachment_metadata = get_attachment_metadata
        self.get_attachment_url = get_attachment_url
        self.model_view = model_view
        self.provider = model_view.provider.lower() if model_view else "openai"
        self.input_modalities = list(model_view.input_modalities or []) if model_view else []

    async def _get_file_metadata(self, file_id, *, completed_only=False) -> dict[str, Any] | None:
        if file_id is None:
            return None
        try:
            metadata = await self.get_attachment_metadata(file_id)
        except FileServiceError as exc:
            if exc.status_code == 404:
                return None
            raise _file_error("文件元数据读取失败", BizCode.FILE_READ_ERROR) from exc
        if completed_only and metadata.get("status") != "completed":
            return None
        return metadata

    async def _get_local_file_metadata(self, file_id, workspace_id) -> dict[str, Any]:
        """校验附件归属并读取已完成的文件元数据。

        租户/上下文归属校验由注入的 file-service `/metadata` 回调承担，
        此处 `workspace_id` 仅保留作非空上下文检查。
        """
        tenant_id = getattr(self.model_view, "tenant_id", None)
        if file_id is None or (workspace_id is None and tenant_id is None):
            raise _file_error("缺少文件归属上下文", BizCode.FILE_NOT_FOUND)
        metadata = await self._get_file_metadata(file_id, completed_only=True)
        if metadata is None:
            raise _file_error("文件不存在、未完成或无权访问", BizCode.FILE_NOT_FOUND)
        return metadata

    async def _hydrate_local_file(
        self,
        file: FileInput,
        workspace_id: uuid.UUID | str | None,
    ) -> int:
        """读取模型侧不可达的附件字节，供出站适配器内联使用。

        - With an upload_file_id, validate ownership and fetch bytes through file-service,
          then populate the name, size and MIME type for downstream processing.
        - 否则仅识别本服务自铸的永久 URL，由本服务自己 HTTP 取回，
          不把该 URL 交给模型，也不接受任意远程 URL（避免 SSRF）。
        """
        existing_content = file.get_content()
        if existing_content is not None:
            if len(existing_content) > get_settings().max_file_size:
                raise _file_error("文件大小不在允许范围内", BizCode.FILE_READ_ERROR)
            return len(existing_content)

        if file.upload_file_id:
            metadata = await self._get_local_file_metadata(file.upload_file_id, workspace_id)
            file_size = int(metadata.get("file_size") or 0)
            if file_size <= 0 or file_size > get_settings().max_file_size:
                raise _file_error("文件大小不在允许范围内", BizCode.FILE_READ_ERROR)

            try:
                content = await self.download_attachment(file.upload_file_id)
            except FileServiceError as exc:
                raise _file_error("文件读取失败", BizCode.FILE_READ_ERROR) from exc
            if len(content) != file_size:
                logger.error(
                    "本地文件大小与元数据不一致",
                    extra={
                        "file_id": str(metadata.get("file_id") or file.upload_file_id),
                        "expected_size": file_size,
                        "actual_size": len(content),
                    },
                )
                raise _file_error("文件读取失败", BizCode.FILE_READ_ERROR)

            file.set_content(content)
            file.name = file.name or metadata.get("file_name")
            file.size = file_size
            file.file_type = _detect_media_type(
                content,
                metadata.get("content_type") or file.file_type,
                "application/octet-stream",
            )
            return file_size

        if not _built_permanent_file_id(file.url):
            # 非本服务铸出的不可达 URL：不自取，交由策略层降级，避免 SSRF。
            raise _file_error("附件 URL 模型侧不可达且无法定位文件", BizCode.FILE_READ_ERROR)

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(file.url, follow_redirects=True)
                response.raise_for_status()
                content = response.content
        except Exception as exc:
            logger.error(f"读取本服务附件 URL 失败: {exc}", exc_info=True)
            raise _file_error("文件读取失败", BizCode.FILE_READ_ERROR)

        if len(content) > get_settings().max_file_size:
            raise _file_error("文件大小不在允许范围内", BizCode.FILE_READ_ERROR)

        file.set_content(content)
        return len(content)

    async def process_files(
        self,
        files: list[FileInput] | None,
        workspace_id: uuid.UUID = None,
        document_image_recognition: bool = False,
        include_processing_errors: bool = True,
        file_upload_config: dict[str, Any] | None = None,
        *,
        use_resolved_url: bool = False,
    ) -> list[dict[str, Any]]:
        """
        处理文件列表，返回 LLM 可用的格式

        Args:
            files: 文件输入列表
            include_processing_errors: 是否把失败文件的占位文本加入结果；为 False 时跳过失败文件并继续处理后续文件
            file_upload_config: 应用文件上传配置（FileUploadConfig.model_dump），
                内联大小上限按其中各类型 *_max_size_mb 生效

        Returns:
            List[Dict]: LLM 可用的内容格式列表（根据 provider 返回不同格式）
        """
        if not files:
            return []

        # 内联单文件上限取应用配置，保证"能上传就能进模型请求"；总量按本次涉及类型
        # 中最大单文件限额的 2 倍派生（与历史口径一致），兜住多附件同时编码的内存峰值。
        inline_limits = _resolve_inline_limits(file_upload_config)
        present_limits = [inline_limits[f.type] for f in files if f.type in inline_limits]
        inline_total_limit = max(present_limits, default=0) * 2

        # 获取对应的策略：已统一走 OpenAI 兼容协议的 provider（dashscope/volcano/
        # openai/minimax/...）都必须产出 OpenAI 多模态格式。is_omni 不再参与判定——
        # ChatTongyi 原生协议退役后，原生 {"type": "image", ...} 只会被兼容端点以
        # 400 invalid_value 拒绝（见 core/models/base.py:get_provider_llm_class）。
        strategy_class = PROVIDER_STRATEGIES.get(self.provider)
        if not strategy_class:
            logger.warning(f"未找到 provider '{self.provider}' 的策略，使用 OpenAI 兼容格式")
            strategy_class = OpenAIFormatStrategy

        result = []
        inline_payload_size = 0
        for idx, file in enumerate(files):
            # 模型侧不可达的附件只能由本服务读取字节后随请求出站，绝不能把
            # FILE_LOCAL_SERVER_URL 或私有 OSS URL 交给模型回拉；公网可达的
            # URL 保持原样直传，不额外搬运字节。
            if not use_resolved_url and _requires_inline_bearer(file):
                if file.type == FileType.VIDEO:
                    # 视频没有通用内联协议：远程存储直达对象地址后交给模型自行判断能否
                    # 拉取；本地磁盘无对象 URL，给出管理员可操作的提示。
                    if Modality.VIDEO in self.input_modalities:
                        if not file.url and file.upload_file_id:
                            file.url = await self._get_video_url(file, workspace_id)
                        if file.url:
                            is_support, content = await self._process_video(
                                file, strategy_class(file)
                            )
                            if is_support or include_processing_errors:
                                result.append(content)
                        elif include_processing_errors:
                            result.append({"type": "text", "text": _VIDEO_UNAVAILABLE_HINT})
                    else:
                        logger.warning(f"不支持的文件类型: {file.type}")
                    continue

                try:
                    inline_size = await self._hydrate_local_file(file, workspace_id)
                except ProfileError as exc:
                    # 单个附件无法内联只降级该附件，不影响同一请求里的其他文件。
                    logger.warning(f"附件内联读取失败，已降级: {exc}")
                    if include_processing_errors:
                        result.append({"type": "text", "text": f"[文件处理失败: {str(exc)}]"})
                    continue
                if file.type in {FileType.IMAGE, FileType.AUDIO}:
                    file_type_limit = inline_limits.get(file.type)
                    if file_type_limit is None:
                        # 未配置内联上限的类型不做大小兜限（如后续新增类型）。
                        inline_payload_size += inline_size
                    elif inline_size > file_type_limit:
                        logger.warning(
                            "附件超过应用配置的内联大小限制",
                            extra={"file_id": str(file.upload_file_id), "size": inline_size},
                        )
                        if include_processing_errors:
                            limit_mb = file_type_limit // (1024 * 1024)
                            result.append(
                                {
                                    "type": "text",
                                    "text": f"[{_FILE_TYPE_LABELS.get(file.type, '文件')}超过单文件大小限制 {limit_mb}MB，未发送给模型，请压缩或拆分后重试]",
                                }
                            )
                        continue
                    elif inline_payload_size + inline_size > inline_total_limit:
                        logger.warning(
                            "本次请求内联附件总大小超过限制",
                            extra={"file_id": str(file.upload_file_id), "size": inline_size},
                        )
                        if include_processing_errors:
                            result.append(
                                {
                                    "type": "text",
                                    "text": "[本次请求附件总大小超限，该文件未发送给模型，请减少附件后重试]",
                                }
                            )
                        continue
                    else:
                        inline_payload_size += inline_size
            elif not file.url:
                file.url = await self.get_file_url(file)

            strategy = strategy_class(file)
            try:
                if file.type == FileType.IMAGE and Modality.IMAGE in self.input_modalities:
                    is_support, content = await self._process_image(file, strategy)
                    if is_support or include_processing_errors:
                        result.append(content)
                elif file.type == FileType.DOCUMENT:
                    is_support, content = await self._process_document(file, strategy)
                    if not is_support and not include_processing_errors:
                        # 只跳过当前失败文档，后续文件仍会继续处理；若最终无成功结果，上层回退已有 summary。
                        continue
                    result.append(content)
                    # 仅当开关开启且模型支持视觉时，才提取文档内嵌图片
                    if document_image_recognition and Modality.IMAGE in self.input_modalities:
                        img_infos = await self.extract_document_images(file)
                        img_result = []
                        for img_info in img_infos:
                            page = img_info["page"]
                            index = img_info["index"]
                            ext = img_info.get("ext", "png")
                            image_bytes = img_info["bytes"]
                            if len(image_bytes) > inline_limits.get(FileType.IMAGE, 0) or (
                                inline_payload_size + len(image_bytes) > inline_total_limit
                            ):
                                logger.warning(
                                    "文档内嵌图片超过内联大小限制，已跳过",
                                    extra={"page": page, "index": index, "size": len(image_bytes)},
                                )
                                continue
                            inline_payload_size += len(image_bytes)
                            try:
                                placeholder = (
                                    f"第{page}页 第{index + 1}张"
                                    if page > 0
                                    else f"第{index + 1}张"
                                )
                                # 文本仅保留位置标记；展示 URL 属于前端/存储层，不得进入公网模型上下文。
                                if result and result[-1].get("type") in ("text", "document"):
                                    key = (
                                        "text"
                                        if "text" in result[-1]
                                        else list(result[-1].keys())[-1]
                                    )
                                    result[-1][key] = (
                                        result[-1].get(key, "") + f"\n[图片 {placeholder}]"
                                    )
                                # 内嵌图片直接以字节形式提供给视觉模型，不创建或暴露内网永久 URL。
                                img_file = FileInput(
                                    type=FileType.IMAGE,
                                    transfer_method=TransferMethod.LOCAL_FILE,
                                    upload_file_id=file.upload_file_id or uuid.uuid4(),
                                    file_type=f"image/{ext}",
                                )
                                img_file.set_content(image_bytes)
                                img_support, img_content = await self._process_image(
                                    img_file, strategy_class(img_file)
                                )
                                if img_support or include_processing_errors:
                                    img_result.append(img_content)
                            except Exception as img_err:
                                logger.warning(f"文档图片处理失败: {img_err}")
                        result.extend(img_result)
                elif file.type == FileType.AUDIO and Modality.AUDIO in self.input_modalities:
                    is_support, content = await self._process_audio(file, strategy)
                    if is_support or include_processing_errors:
                        result.append(content)
                elif file.type == FileType.VIDEO and Modality.VIDEO in self.input_modalities:
                    is_support, content = await self._process_video(file, strategy)
                    if is_support or include_processing_errors:
                        result.append(content)
                else:
                    logger.warning(f"不支持的文件类型: {file.type}")
            except Exception as e:
                logger.error(
                    "处理文件失败",
                    extra={"file_index": idx, "file_type": file.type, "error": str(e)},
                    exc_info=True,
                )
                # 默认保留历史错误占位；关闭后只跳过当前失败文件，后续文件仍会继续处理。
                if include_processing_errors:
                    result.append({"type": "text", "text": f"[文件处理失败: {str(e)}]"})

        logger.info(f"成功处理 {len(result)}/{len(files)} 个文件，provider={self.provider}")
        return result

    async def _process_image(self, file: FileInput, strategy) -> tuple[bool, dict[str, Any]]:
        """处理图片文件。"""
        try:
            return await strategy.format_image(file.url, content=file.get_content())
        except Exception as e:
            logger.error(f"处理图片失败: {e}", exc_info=True)
            return False, {
                "type": "text",
                "text": f"[图片处理失败: {str(e)}]",
            }

    async def _process_document(self, file: FileInput, strategy) -> tuple[bool, dict[str, Any]]:
        """处理文档文件（PDF、Word 等），仅向模型传递提取出的内容。"""
        if not _requires_inline_bearer(file):
            return True, {
                "type": "text",
                "text": f'<document url="{file.url}">\n{await self.extract_document_text(file)}\n</document>',
            }

        text = await self.extract_document_text(file)
        return await strategy.format_document(file.name or "unknown", text)

    async def _process_audio(self, file: FileInput, strategy) -> tuple[bool, dict[str, Any]]:
        """处理音频文件（原生音频内联；转写需求走模型服务 asr 族，不在此内联转换）。"""
        try:
            return await strategy.format_audio(
                file.file_type or "",
                file.url,
                file.get_content(),
            )
        except Exception as e:
            logger.error(f"处理音频失败: {e}", exc_info=True)
            return False, {
                "type": "text",
                "text": f"[音频处理失败: {str(e)}]",
            }

    async def _process_video(self, file: FileInput, strategy) -> tuple[bool, dict[str, Any]]:
        """处理视频文件。"""
        try:
            return await strategy.format_video(file.url, content=file.get_content())
        except Exception as e:
            logger.error(f"处理视频失败: {e}", exc_info=True)
            return False, {
                "type": "text",
                "text": f"[视频处理失败: {str(e)}]",
            }

    async def _get_video_url(
        self,
        file: FileInput,
        workspace_id: uuid.UUID | str | None,
    ) -> str | None:
        """解析发给模型的视频 URL。

        远程后端（OSS/S3/MinIO）返回直达的对象预签名 URL；平台自身的代理地址
        （localhost/内网）会被云端模型的参数校验判为非法。本地磁盘没有对象 URL，
        返回 None，由调用方给出管理员提示。远程 URL 不做可达性判断，模型能否实际
        拉取交由模型侧处理。
        """
        storage = self.attachment_storage.backend
        if isinstance(storage, LocalStorage):
            return None
        # 铸预签名 URL 前先做归属/租户范围校验。
        await self._get_local_file_metadata(file.upload_file_id, workspace_id)
        # 不传 file_name：避免强制 Content-Disposition: attachment。
        return await self._sign_attachment_url(file.upload_file_id)

    async def _sign_attachment_url(self, file_id: uuid.UUID) -> str:
        """向 file-service 签发临时访问 URL；调用方必须先完成归属校验。"""
        try:
            return await self.get_attachment_url(file_id, expires=86400)
        except FileServiceError as exc:
            raise _file_error("无法生成附件访问地址", BizCode.FILE_READ_ERROR) from exc

    async def resolve_uploaded_file_url(
        self,
        file: FileInput,
        workspace_id: uuid.UUID | str | None,
        *,
        get_permanent_url: Callable[[uuid.UUID], Awaitable[str]] | None = None,
    ) -> FileInput:
        metadata = await self._get_local_file_metadata(file.upload_file_id, workspace_id)
        if get_permanent_url is not None:
            url = await get_permanent_url(file.upload_file_id)
        elif isinstance(self.attachment_storage.backend, LocalStorage):
            url = self._permanent_attachment_url(file.upload_file_id)
        else:
            url = await self._sign_attachment_url(file.upload_file_id)
        if not url:
            raise _file_error("无法生成试运行附件地址", BizCode.FILE_READ_ERROR)
        file_type = metadata.get("content_type")
        file_ext = metadata.get("file_ext")
        if file.type == FileType.AUDIO and file_ext:
            file_type = f"audio/{file_ext.lstrip('.').lower()}"
        raw_size = metadata.get("file_size")
        return file.model_copy(update={
            "transfer_method": TransferMethod.REMOTE_URL,
            "upload_file_id": None,
            "url": url,
            "name": file.name or metadata.get("file_name"),
            "file_type": file_type,
            "size": int(raw_size) if raw_size is not None else None,
        })

    @staticmethod
    def _permanent_attachment_url(file_id: uuid.UUID) -> str:
        server_url = get_settings().file_local_server_url.rstrip("/")
        return f"{server_url}/storage/permanent/{file_id}"

    async def get_file_url(self, file: FileInput) -> str:
        """
        获取文件的访问 URL

        Args:
            file: File Input Struct

        Returns:
            str: 文件访问 URL（永久URL）

        Raises:
            BusinessException: 文件不存在
        """
        if file.transfer_method == TransferMethod.REMOTE_URL:
            return file.url
        else:
            file_id = file.upload_file_id

            # 查询 FileMetadata
            file_metadata = await self._get_file_metadata(file_id, completed_only=True)

            if not file_metadata:
                raise _file_error(f"文件不存在或已删除: {file_id}", BizCode.NOT_FOUND)

            # 返回永久URL
            return self._permanent_attachment_url(file_id)

    async def extract_document_text(self, file: FileInput) -> str:
        """
        提取文档文本内容

        Args:
            file: 文件输入

        Returns:
            str: 提取的文本内容
        """
        try:
            file_content = file.get_content()
            if not file_content:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    response = await client.get(file.url, follow_redirects=True)
                    response.raise_for_status()
                    file_content = response.content
                    file.set_content(file_content)
            file_mime_type = magic.from_buffer(file_content, mime=True)
            if file_mime_type in TEXT_MIME:
                return self._decode_text_safe(file_content)
            elif file_mime_type in PDF_MIME:
                return await self._extract_pdf_text(file_content)
            elif self._is_word_file(file_content, file_mime_type):
                return await self._extract_word_text(file_content)
            elif self._is_excel_file(file_content, file_mime_type):
                return await self._extract_xlsx_text(file_content)
            elif file_mime_type in CSV_MIME:
                return await self._extract_csv_text(file_content)
            elif file_mime_type in JSON_MIME:
                return await self._extract_json_text(file_content)
            else:
                return f"[Unsupported file type: {file_mime_type}]"
        except httpx.HTTPError as exc:
            logger.error("Failed to fetch document: %s", type(exc).__name__)
            return "[Failed to load file.]"
        except Exception as e:
            logger.error(f"Failed to load file. - {e}")
            return "[Failed to load file.]"

    async def extract_document_images(self, file: FileInput) -> list[dict]:
        """
        提取文档中的内嵌图片（支持 PDF 和 DOCX），附带位置信息。

        Returns:
            list[dict]: 每项包含:
                - bytes: 图片二进制
                - page: 所在页码（PDF 从 1 开始，DOCX 为 0）
                - index: 该页/文档内的图片序号（从 0 开始）
                - ext: 图片扩展名（如 png、jpeg）
        """
        try:
            file_content = file.get_content()
            if not file_content:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    response = await client.get(file.url, follow_redirects=True)
                    response.raise_for_status()
                    file_content = response.content
                    file.set_content(file_content)

            file_mime_type = magic.from_buffer(file_content, mime=True)
            if file_mime_type in PDF_MIME:
                return self._extract_pdf_images(file_content)
            elif self._is_word_file(file_content, file_mime_type):
                return self._extract_docx_images(file_content)
            return []
        except Exception as e:
            logger.error(f"提取文档图片失败: {e}")
            return []

    @staticmethod
    def _extract_pdf_images(file_content: bytes) -> list[dict]:
        """从 PDF 提取内嵌图片，附带页码和序号"""
        images = []
        import fitz  # PyMuPDF

        try:
            doc = fitz.open(stream=file_content, filetype="pdf")
            for page_num, page in enumerate(doc, start=1):
                for idx, img in enumerate(page.get_images(full=True)):
                    xref = img[0]
                    base_image = doc.extract_image(xref)
                    images.append(
                        {
                            "bytes": base_image["image"],
                            "ext": base_image.get("ext", "png"),
                            "page": page_num,
                            "index": idx,
                        }
                    )
            doc.close()
        except ImportError:
            logger.warning("PyMuPDF 未安装，无法提取 PDF 图片，请执行: uv add pymupdf")
        except Exception as e:
            logger.error(f"提取 PDF 图片失败: {e}")
        return images

    @staticmethod
    def _extract_docx_images(file_content: bytes) -> list[dict]:
        """从 DOCX 提取内嵌图片，附带序号（DOCX 无页码概念，page 固定为 0）"""
        images = []
        try:
            if file_content[:2] != b"PK":
                return []
            with zipfile.ZipFile(io.BytesIO(file_content)) as zf:
                media_files = sorted(
                    name
                    for name in zf.namelist()
                    if name.startswith("word/media/") and not name.endswith("/")
                )
                for idx, name in enumerate(media_files):
                    ext = name.rsplit(".", 1)[-1].lower() if "." in name else "png"
                    images.append(
                        {
                            "bytes": zf.read(name),
                            "ext": ext,
                            "page": 0,
                            "index": idx,
                        }
                    )
        except Exception as e:
            logger.error(f"提取 DOCX 图片失败: {e}")
        return images

    @staticmethod
    async def _extract_pdf_text(file_content: bytes) -> str:
        """提取 PDF 文本"""
        try:
            # 使用 BytesIO 读取 PDF
            text_parts = []
            pdf_file = io.BytesIO(file_content)
            pdf_reader = PdfReader(pdf_file)
            for page in pdf_reader.pages:
                text_parts.append(page.extract_text())
            return "\n".join(text_parts)
        except Exception as e:
            logger.error(f"提取 PDF 文本失败: {e}")
            return f"[PDF 提取失败: {str(e)}]"

    @staticmethod
    async def _extract_word_text(file_content: bytes) -> str:
        """提取 Word 文档文本（支持 .docx 和旧版 .doc）"""
        # 先尝试 docx（ZIP 格式）
        if file_content[:2] == b"PK":
            try:
                word_file = io.BytesIO(file_content)
                doc = Document(word_file)
                text_lines = []
                for p in doc.paragraphs:
                    text = p.text.strip()
                    if text:
                        text_lines.append(text)

                for table in doc.tables:
                    for row in table.rows:
                        for cell in row.cells:
                            text = cell.text.strip()
                            if text:
                                text_lines.append(text)

                full_text = "\n".join(text_lines)
                return full_text.strip() or "[docx 文件无文本内容]"
            except Exception as e:
                logger.error(f"提取 docx 文本失败: {str(e)}", exc_info=True)
                return f"[docx 提取失败: {str(e)}]"

        # 旧版 .doc（OLE2/CFB 格式），按 Word Binary Format 规范解析 piece table
        try:
            ole = olefile.OleFileIO(io.BytesIO(file_content))
            word_stream = ole.openstream("WordDocument").read()

            # FIB offset 0xA bit9 决定使用 0Table 还是 1Table
            fib_flags = struct.unpack_from("<H", word_stream, 0xA)[0]
            table_name = "1Table" if (fib_flags & 0x0200) else "0Table"
            table_stream = ole.openstream(table_name).read()

            # 从 FIB 读取 fcClx/lcbClx 定位 piece table
            fc_clx, lcb_clx = struct.unpack_from("<II", word_stream, 0x1A2)
            clx = table_stream[fc_clx : fc_clx + lcb_clx]

            # 解析 CLX，找到 PlcPcd（piece table）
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

            # PlcPcd: (n+1) 个 CP（4字节）+ n 个 PCD（8字节）
            n_pieces = (len(plc_pcd) - 4) // 12
            cp_array = [struct.unpack_from("<I", plc_pcd, k * 4)[0] for k in range(n_pieces + 1)]

            parts = []
            for k in range(n_pieces):
                fc_value = struct.unpack_from("<I", plc_pcd, (n_pieces + 1) * 4 + k * 8 + 2)[0]
                is_ansi = bool(fc_value & 0x40000000)
                fc = fc_value & 0x3FFFFFFF
                char_count = cp_array[k + 1] - cp_array[k]

                if is_ansi:
                    parts.append(
                        word_stream[fc : fc + char_count].decode("cp1252", errors="replace")
                    )
                else:
                    parts.append(
                        word_stream[fc : fc + char_count * 2].decode("utf-16-le", errors="replace")
                    )

            ole.close()
            result = re.sub(r"[\x00-\x1f\x7f]", "", "".join(parts))
            return result.strip()

        except Exception as e:
            logger.error(f"提取 doc 文本失败: {e}")
            return f"[doc 提取失败: {str(e)}]"

    @staticmethod
    async def _extract_xlsx_text(file_content: bytes) -> str:
        """提取 Excel 文本（支持 .xlsx 和旧版 .xls）"""
        # xlsx（ZIP 格式）
        if file_content[:2] == b"PK":
            try:
                wb = openpyxl.load_workbook(
                    io.BytesIO(file_content), read_only=True, data_only=True
                )
                parts = []
                for sheet in wb.worksheets:
                    parts.append(f"[Sheet: {sheet.title}]")
                    for row in sheet.iter_rows(values_only=True):
                        parts.append("\t".join("" if v is None else str(v) for v in row))
                return "\n".join(parts)
            except Exception as e:
                # openpyxl 对不规范 styles.xml（如空 <fill/>）零容忍，会抛
                # TypeError: expected <class 'openpyxl.styles.fills.Fill'>；
                # calamine（Rust 实现，不解析 styles.xml）可正常读取此类文件
                logger.warning(f"openpyxl 提取 xlsx 文本失败: {e}，尝试 calamine 降级读取")
                try:
                    from python_calamine import CalamineWorkbook

                    cwb = CalamineWorkbook.from_filelike(io.BytesIO(file_content))
                    parts = []
                    for sheet_name in cwb.sheet_names:
                        parts.append(f"[Sheet: {sheet_name}]")
                        for row in cwb.get_sheet_by_name(sheet_name).to_python():
                            parts.append("\t".join("" if v is None else str(v) for v in row))
                    return "\n".join(parts)
                except Exception as e_fallback:
                    logger.error(f"提取 xlsx 文本失败: openpyxl({e}), calamine({e_fallback})")
                    return f"[xlsx 提取失败: {str(e_fallback)}]"

        # xls（OLE2/BIFF 格式）
        try:
            import xlrd

            wb = xlrd.open_workbook(file_contents=file_content)
            parts = []
            for sheet in wb.sheets():
                parts.append(f"[Sheet: {sheet.name}]")
                for row_idx in range(sheet.nrows):
                    parts.append(
                        "\t".join(str(sheet.cell_value(row_idx, col)) for col in range(sheet.ncols))
                    )
            return "\n".join(parts)
        except Exception as e:
            logger.error(f"提取 xls 文本失败: {e}")
            return f"[xls 提取失败: {str(e)}]"

    async def _extract_csv_text(self, file_content: bytes) -> str:
        """提取 CSV 文本"""
        try:
            text = self._decode_text_safe(file_content)
            reader = csv.reader(io.StringIO(text))
            return "\n".join("\t".join(row) for row in reader)
        except Exception as e:
            logger.error(f"提取 CSV 文本失败: {e}")
            return f"[CSV 提取失败: {str(e)}]"

    async def _extract_json_text(self, file_content: bytes) -> str:
        """提取 JSON 文本"""
        try:
            text = self._decode_text_safe(file_content)
            data = json.loads(text)
            return json.dumps(data, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"提取 JSON 文本失败: {e}")
            return f"[JSON 提取失败: {str(e)}]"

    def _is_word_file(self, file_content: bytes, mime_type: str) -> bool:
        """判断是不是 Word 文件（doc / docx），不依赖后缀"""
        # 旧版 .doc
        if mime_type == "application/msword":
            return True

        # 新版 .docx（ZIP 内部包含 word/document.xml）
        header = file_content[:4]
        if header == b"PK\x03\x04":
            try:
                with zipfile.ZipFile(io.BytesIO(file_content)) as zf:
                    return "word/document.xml" in zf.namelist()
            except:
                pass

        return False

    def _is_excel_file(self, file_content: bytes, mime_type: str) -> bool:
        """判断是不是 Excel 文件（xls / xlsx），不依赖后缀"""
        # 旧版 .xls
        if mime_type == "application/vnd.ms-excel":
            return True

        # 新版 .xlsx（ZIP 内部包含 xl/workbook.xml）
        header = file_content[:4]
        if header == b"PK\x03\x04":
            try:
                with zipfile.ZipFile(io.BytesIO(file_content)) as zf:
                    return "xl/workbook.xml" in zf.namelist()
            except:
                pass

        return False

    @staticmethod
    def _decode_text_safe(file_content: bytes) -> str:
        """
        【万能文本解码】
        自动检测编码，支持 utf-8 / gbk / gb2312 / utf-8-sig / ascii 等
        永远不报错，永远不乱码
        """
        if not file_content:
            return ""

        # 1. 自动检测文件编码
        detect = chardet.detect(file_content)
        encoding = detect.get("encoding") or "utf-8"
        encoding = encoding.lower()

        # 2. 兼容常见中文编码
        # 注意：不能用 latin-1 兜底——它逐字节 1:1 映射且永不失败，会把
        # ZIP/PDF 等二进制“成功”解码成含 NUL(\\x00) 的字符串，写入
        # PostgreSQL 时触发 CharacterNotInRepertoireError。
        compatible_encodings = ["utf-8", "gbk", "gb18030", "gb2312", "ascii"]

        # 3. 按优先级尝试解码
        for enc in [encoding] + compatible_encodings:
            if not enc:
                continue
            try:
                return sanitize_text(file_content.decode(enc.strip()))
            except (UnicodeDecodeError, LookupError):
                continue

        # 终极兜底：非法字节替换为 U+FFFD，同时剥除 NUL
        return sanitize_text(file_content.decode("utf-8", errors="replace"))


def _file_error(message, code=BizCode.INTERNAL_ERROR):
    return ProfileError(code, message, status_code=200)
