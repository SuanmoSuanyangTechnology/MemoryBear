"""Synchronous document parsing orchestration for the document worker."""

# ruff: noqa: E501

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import copy_context
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any, cast
from urllib.parse import urlsplit

from jinja2.sandbox import ImmutableSandboxedEnvironment
from pypdf import PdfReader
from pypdf.errors import FileNotDecryptedError, PdfReadError, WrongPasswordError
from redbear_model import ModelConfigSnapshot

from ..application.runtime import ProcessRuntime
from ..errors.mapping import map_model_error, model_progress_reason
from ..errors.model_errors import MODEL_FIELD_ROLES, ModelFailure, model_error
from ..integrations.model.asr_video import (
    AudioTranscriptionChunkModel,
    VideoUnderstandingChunkModel,
)
from ..integrations.model.chat import RedBearChatModel
from ..integrations.model.invoke_backend import ref_from_view
from ..integrations.model.vision import QWenCV as ImageQWenCV
from ..models.owned import Document, Knowledge
from ..models.references import Workspace
from ..parser_configuration import to_runtime
from ..processing.recorder import recording
from ..processing.telemetry import note
from ..rag.chunk.context import (
    ChunkOutputMode,
    build_chunk_context,
    is_direct_image_vision_enabled,
    is_embedded_image_vision_enabled,
)
from ..rag.chunk.hierarchy import GroupedChildChunks, validate_parent_child_result
from ..rag.chunk.limits import enforce_input_limits
from ..rag.chunk.llm_cache import get_llm_cache, set_llm_cache
from ..rag.chunk.metadata import merge_parser_metadata
from ..rag.chunk.router import FileTypeRouter
from ..rag.chunk.token_utils import num_tokens_from_string, truncate
from ..rag.knowledge_graph import GraphPipeline, is_graph_enabled, resolve_graph_pipeline
from ..rag.models.chunk import DocumentChunk
from ..rag.models.task_runtime import TaskModelFactory
from ..repositories.chunks import BatchSuperseded
from ..repositories.parser_configuration import (
    ParserConfigurationRepository,
    document_configuration,
    knowledge_configuration,
    load_document_chunk_groups,
)
from ..tasks.observability import BusinessOutcome, TaskRun
from ..utils.datetime_utils import to_timestamp_ms
from ..utils.progress import merge_progress, progress_line
from ..utils.progress_errors import MODEL_CONFIG, failure, model_advice
from .chunk_batches import batch_identity, fail_batch, persist_batch, start_batch
from .chunk_policy import inherit_pending_chunking, with_inherited_method
from .document_models import load_workspace_media_models, resolve_document_models
from .document_task_lifecycle import DocumentTaskAborted, ensure_document_active
from .knowledge_file_storage import KnowledgeFileStorage
from .knowledge_model_validation import knowledge_model_accessible, matches_knowledge_model_field

logger = logging.getLogger(__name__)

DEFAULT_PARSE_TO_PAGE = 100_000
NON_VECTORIZED_CHUNK_TYPES = {"source", "parent"}
MEDIA_SIGNED_URL_EXPIRES_SECONDS = 3600
_AUDIO_PATTERN = re.compile(
    r"\.(da|wave|wav|mp3|aac|flac|ogg|aiff|au|midi|wma|"
    r"realaudio|vqf|oggvorbis|ape?)$",
    re.IGNORECASE,
)
_VIDEO_PATTERN = re.compile(
    r"\.(mp4|mov|avi|flv|mpeg|mpg|webm|wmv|3gp|3gpp|mkv?)$",
    re.IGNORECASE,
)
_DIRECT_IMAGE_PATTERN = re.compile(r"\.(png|jpeg|jpg|webp|gif)$", re.IGNORECASE)
_EMBEDDED_IMAGE_PATTERN = re.compile(
    r"\.(pdf|docx|pptx|ppt|md|markdown)$",
    re.IGNORECASE,
)
_THINK_PREFIX = re.compile(r"^.*</think>", re.DOTALL)
_QA_LINE = re.compile(r"^Q:\s*(.+?)\s+A:\s*(.+)$", re.IGNORECASE)
_QA_TEMPLATE = """## Role
You are a text analyzer and knowledge extraction expert.

## Task
Generate question-answer pairs from the given text content.

## Requirements
- Understand and summarize the text content, then generate up to {{ topn }} important question-answer pairs.
- Each question-answer pair MUST be on a single line, formatted as: Q: <question> A: <answer>
- The questions SHOULD NOT have overlapping meanings.
- The questions SHOULD cover the main content of the text as much as possible.
- The answers MUST be concise, accurate, and directly derived from the text content.
- The answers SHOULD be self-contained and understandable without additional context.
- Both questions and answers MUST be in the same language as the given text content.
- If the text is too short or lacks substantive content, generate fewer pairs rather than padding.
- Output question-answer pairs ONLY, no extra explanation or commentary.

## Example Output
Q: What is the capital of France? A: The capital of France is Paris.
Q: When was the Eiffel Tower built? A: The Eiffel Tower was built in 1889.
"""
# qa_prompt templates come from user-editable document parser_config; a plain
# Environment would let them reach Python internals (SSTI -> RCE).
_QA_ENV = ImmutableSandboxedEnvironment(autoescape=False, trim_blocks=True, lstrip_blocks=True)


@dataclass(frozen=True)
class ParseDocumentSnapshot:
    document_id: uuid.UUID
    knowledge_id: uuid.UUID
    workspace_id: uuid.UUID
    tenant_id: uuid.UUID
    file_id: uuid.UUID
    file_name: str
    source_file_name: str
    file_created_at_ms: int | None
    parser_config: dict[str, Any]
    parent_child_mode: bool
    embedding_id: uuid.UUID | None
    llm_id: uuid.UUID | None
    image2text_id: uuid.UUID | None
    audio2text_id: uuid.UUID | None
    video2text_id: uuid.UUID | None
    rag_enabled: bool = True
    model_sources: dict[str, str | None] = field(default_factory=dict)
    workspace_media_models: dict[str, ModelConfigSnapshot] = field(default_factory=dict)


@dataclass(frozen=True)
class ParseDocumentPreflight:
    vision_model: Any
    chat_model: Any
    auto_questions_topn: int


class _ParseAborted(RuntimeError):
    pass


def _failure_code(exc: Exception, empty: bool) -> str:
    # 对外只返回可枚举原因，原始异常和文件路径留在原诊断链路。
    if empty:
        return "KB_DOC_EMPTY"
    for cause in (exc, exc.__cause__):
        if isinstance(cause, (FileNotDecryptedError, WrongPasswordError)):
            return "KB_DOC_ENCRYPTED"
        if isinstance(cause, PdfReadError):
            return "KB_DOC_UNREADABLE"
    return "KB_DOC_PROCESSING_FAILED"


def _parse_failure_hint(exc: Exception) -> str | None:
    # 只根据确定的类型提示解密或检查文件，不能把服务异常一概归咎于原文件。
    for cause in (exc, exc.__cause__):
        if isinstance(cause, (FileNotDecryptedError, WrongPasswordError)):
            return "PDF 已加密，请解除密码保护后重新上传"
        if isinstance(cause, PdfReadError):
            return "无法读取 PDF，请确认文件能正常打开，或重新导出后上传"
    if isinstance(exc, ValueError) and exc.args in (
        ("MinerU returned no text content for image OCR mode.",),
        ("MinerU returned empty Markdown for image OCR mode.",),
    ):
        return "未识别到文字，请检查图片清晰度或调整图片解析设置"
    if isinstance(exc, RuntimeError) and exc.args == ("llm model config is unavailable",):
        return MODEL_CONFIG
    return None


def _parser_message(message: str | None) -> str | None:
    """只展示可确认的解析事件。内部回调可能带路径、任务标识或异常原文。"""
    if not isinstance(message, str):
        return None
    image = re.search(r" image vision (finished|failed): (\d+)/(\d+)\.$", message)
    if image:
        if image[1] == "failed":
            return "部分图片未能识别，请检查图片内容和识别结果"
        return f"图片识别进度，已处理 {image[2]}/{image[3]} 张"
    if message.startswith("Failed to chunk embed "):
        return "部分附件未能解析，正文将继续处理。请检查附件能否正常打开"
    return {
        "Convert presentation to PDF.": "正在转换演示文稿",
        "Use TextLn to recognize the PDF.": "正在识别 PDF 内容",
        "Submit MinerU V3 task.": "正在识别文档版面",
        "Start to parse image.": "正在识别图片内容",
        "Use media model to transcribe audio.": "正在转写音频",
        "Finish audio transcription.": "音频转写完成",
        "Finish video transcription.": "视频内容提取完成",
        "Tika is unavailable; legacy DOC returned no chunks.": "Word 文档暂时无法解析，请稍后重试或另存为 DOCX 后上传",
    }.get(message)


def _load_snapshot(
    runtime: ProcessRuntime,
    document_id: uuid.UUID,
    file_name: str,
) -> ParseDocumentSnapshot:
    with runtime.database.sync_session() as session:
        document = session.get(Document, document_id)
        if document is None:
            raise ValueError(f"Document {document_id} not found")
        knowledge = session.get(Knowledge, document.kb_id)
        if knowledge is None:
            raise ValueError(f"Knowledge {document.kb_id} not found")
        workspace = session.get(Workspace, knowledge.workspace_id)
        if workspace is None:
            raise ValueError(f"Workspace {knowledge.workspace_id} not found")

        effective_file_name = file_name or document.file_name
        configuration = ParserConfigurationRepository(session).get_effective_knowledge(
            cast(uuid.UUID, knowledge.id)
        )
        if configuration is None:
            raise ValueError(f"Knowledge configuration {knowledge.id} not found")
        saved = document_configuration(document)
        # 兼容升级前已投递的旧任务，不能把占位 custom 当成最终策略。
        if document.chunk_policy_pending:
            if configuration.chunk_method is None:
                groups = load_document_chunk_groups(session, {knowledge.id}).get(knowledge.id, set())
                configuration = with_inherited_method(configuration, groups)
            if configuration.chunk_method is None:
                raise ValueError("文档尚未确认分块策略")
            saved = inherit_pending_chunking(saved, configuration)
        workspace_models = load_workspace_media_models(session, saved, configuration, workspace)
        models = resolve_document_models(
            saved, configuration, workspace_models=workspace_models,
        )
        return ParseDocumentSnapshot(
            document_id=document.id,
            knowledge_id=knowledge.id,
            workspace_id=knowledge.workspace_id,
            tenant_id=workspace.tenant_id,
            file_id=document.file_id,
            file_name=effective_file_name,
            source_file_name=document.file_name,
            file_created_at_ms=to_timestamp_ms(document.created_at),
            parser_config=to_runtime(saved),
            parent_child_mode=saved.chunk_method == "parent_child",
            embedding_id=knowledge.embedding_id,
            llm_id=knowledge.llm_id,
            image2text_id=models.vision,
            audio2text_id=models.audio,
            video2text_id=models.video,
            rag_enabled=configuration.index_strategy in {"rag", "rag_wiki"},
            model_sources=models.sources,
            workspace_media_models=workspace_models,
        )


def _clear_parse_state(runtime: ProcessRuntime, document_id: object) -> None:
    try:
        redis = runtime.redis.sync_client()
        from ..tasks.observability import current_parent_task_id
        from ..tasks.state import release_parse_task

        release_parse_task(redis, document_id, current_parent_task_id() or "")
        # Let the existing cancellation marker expire naturally so an upload
        # still running after a worker interruption can observe it.
    except Exception as exc:  # noqa: BLE001 - cleanup must not replace task results.
        logger.warning(
            "Failed to clear parse state: document=%s error_type=%s",
            document_id,
            type(exc).__name__,
        )


def _should_abort(runtime: ProcessRuntime, document_id: uuid.UUID, *,
                  source_task_id: str | None = None) -> bool:
    try:
        ensure_document_active(runtime, document_id, source_task_id=source_task_id)
        return False
    except DocumentTaskAborted:
        logger.info("Document parsing cancelled: document=%s", document_id)
        return True


def _download_file(runtime: ProcessRuntime, file_key: str) -> bytes:
    storage = KnowledgeFileStorage(runtime.storage)
    return runtime.run_async(lambda: storage.download(file_key))


def _estimate_pages(file_name: str, file_binary: bytes) -> int | None:
    if not file_name.lower().endswith(".pdf"):
        return None
    try:
        return len(PdfReader(BytesIO(file_binary)).pages)
    except Exception:  # noqa: BLE001 - page estimation must never block parsing.
        return None


def _media_file_url(
    runtime: ProcessRuntime,
    file_key: str,
    snapshot: ParseDocumentSnapshot,
) -> str:
    # 内网 MinIO 的签名地址对外不可达时，复用已配置的 HTTPS 文件网关。
    if runtime.settings.storage_type == "minio":
        prefix = runtime.settings.file_local_server_url.strip().rstrip("/")
        try:
            parts = urlsplit(prefix)
            if (
                parts.scheme == "https" and parts.hostname and parts.username is None
                and (parts.port is None or parts.port > 0) and not any(c.isspace() for c in prefix)
                and not parts.query and not parts.fragment
            ):
                return f"{prefix}/files/{snapshot.file_id}?original=true"
        except ValueError:
            logger.warning("文件网关地址无效，改用存储签名地址")
    storage = KnowledgeFileStorage(runtime.storage)
    url = runtime.run_async(
        lambda: storage.get_signed_url(
            file_key,
            expires=MEDIA_SIGNED_URL_EXPIRES_SECONDS,
            file_name=snapshot.source_file_name,
        )
    )
    if not url:
        raise RuntimeError("Selected media model requires an externally accessible file URL")
    return url


def document_media_field(file_name: str) -> str:
    if _AUDIO_PATTERN.search(file_name):
        return "audio2text_id"
    if _VIDEO_PATTERN.search(file_name):
        return "video2text_id"
    return "image2text_id"


def build_document_vision_model(
    runtime: ProcessRuntime,
    snapshot: ParseDocumentSnapshot,
    file_key: str,
):
    field_name = document_media_field(snapshot.file_name)
    if field_name == "image2text_id":
        needs_image_model = (
            bool(_DIRECT_IMAGE_PATTERN.search(snapshot.file_name))
            and is_direct_image_vision_enabled(snapshot.parser_config)
        ) or (
            bool(_EMBEDDED_IMAGE_PATTERN.search(snapshot.file_name))
            and is_embedded_image_vision_enabled(snapshot.parser_config)
        )
        if not needs_image_model:
            return None
    model_id = getattr(snapshot, field_name)
    if model_id is None:
        if field_name != "image2text_id":
            raise model_error(MODEL_FIELD_ROLES[field_name], ModelFailure.CONFIG_INVALID)
        return None
    config = snapshot.workspace_media_models.get(field_name)
    if config is None:
        try:
            config = TaskModelFactory(runtime).resolve_view(model_id, snapshot.tenant_id)
        except Exception as exc:
            raise map_model_error(exc, model_role=MODEL_FIELD_ROLES[field_name]) from exc
    if not knowledge_model_accessible(config, snapshot.tenant_id):
        raise model_error(MODEL_FIELD_ROLES[field_name], ModelFailure.CONFIG_INVALID)
    if not matches_knowledge_model_field(field_name, config.profile, config.provider):
        raise model_error(MODEL_FIELD_ROLES[field_name], ModelFailure.CAPABILITY_MISMATCH)
    ref = ref_from_view(config, snapshot.tenant_id, workspace_id=snapshot.workspace_id)
    if field_name == "audio2text_id":
        return AudioTranscriptionChunkModel.for_invoke_sync_ref(
            ref, pool=runtime.model_runtime,
            file_url=_media_file_url(runtime, file_key, snapshot),
        )
    if field_name == "video2text_id":
        return VideoUnderstandingChunkModel.for_invoke_sync_ref(
            ref, pool=runtime.model_runtime,
            video_url=_media_file_url(runtime, file_key, snapshot),
            lang="Chinese",
        )
    return ImageQWenCV.for_invoke_sync_ref(ref, pool=runtime.model_runtime, lang="Chinese")


def _preflight_document(
    runtime: ProcessRuntime,
    snapshot: ParseDocumentSnapshot,
    file_key: str,
) -> ParseDocumentPreflight:
    factory = TaskModelFactory(runtime)
    auto_questions_topn = (
        int(snapshot.parser_config.get("auto_questions", 0) or 0)
        if snapshot.rag_enabled and not snapshot.parent_child_mode else 0
    )
    chat_model = None
    if auto_questions_topn:
        if snapshot.llm_id is None:
            raise RuntimeError("llm model config is unavailable")
        llm_config = factory.resolve_chat(snapshot.llm_id, snapshot.tenant_id)
        chat_model = RedBearChatModel.for_invoke_sync_ref(
            ref_from_view(llm_config, snapshot.tenant_id),
            pool=runtime.model_runtime,
        )

    vision_model = build_document_vision_model(runtime, snapshot, file_key)
    return ParseDocumentPreflight(
        vision_model=vision_model,
        chat_model=chat_model,
        auto_questions_topn=auto_questions_topn,
    )


_INVALID_PARSED_TEXT = re.compile(r"[\x00\ud800-\udfff]")


def _clean_parsed_text(value: str) -> str:
    if not _INVALID_PARSED_TEXT.search(value):
        return value
    # 合并可还原的 UTF-16 代理对，仅替换孤立码位和 PostgreSQL 不接受的 NUL。
    return value.replace("\x00", "\ufffd").encode("utf-16-le", "surrogatepass").decode(
        "utf-16-le", "replace"
    )


def _clean_parsed_chunks(items: list[dict]) -> int:
    changed = 0
    for item in items:
        text = item["content_with_weight"]
        clean = _clean_parsed_text(text)
        if clean != text:
            item["content_with_weight"] = clean
            changed += 1
        metadata = item.get("metadata") or {}
        for key in ("heading", "vision_text"):
            if isinstance(metadata.get(key), str):
                metadata[key] = _clean_parsed_text(metadata[key])
        path = metadata.get("heading_path")
        if isinstance(path, list):
            metadata["heading_path"] = [
                _clean_parsed_text(part) if isinstance(part, str) else part for part in path
            ]
    return changed


def parse_document_chunks(
    runtime: ProcessRuntime,
    snapshot: ParseDocumentSnapshot,
    file_binary: bytes,
    progress_callback,
    vision_model,
    *,
    preview: bool = False,
    on_source_parsed=None,
):
    output_mode = (
        ChunkOutputMode.PARENT_CHILD if snapshot.parent_child_mode else ChunkOutputMode.NORMAL
    )
    context = build_chunk_context(
        filename=snapshot.file_name,
        binary=file_binary,
        from_page=0,
        to_page=5 if preview else DEFAULT_PARSE_TO_PAGE,
        callback=progress_callback,
        vision_model=vision_model,
        parser_config=snapshot.parser_config,
        is_root=False,
        chunk_output_mode=output_mode,
        tenant_id=str(snapshot.tenant_id),
        workspace_id=str(snapshot.workspace_id),
        knowledge_id=str(snapshot.knowledge_id),
        document_id=str(snapshot.document_id),
        source_file_id=str(snapshot.file_id),
        source_file_name=snapshot.source_file_name,
        runtime=runtime,
        preview=preview,
        on_source_parsed=on_source_parsed,
    )
    parsed = FileTypeRouter().route(snapshot.file_name).run(context)
    # 预览、自动问答和持久化共用解析结果，保留父子块类型与索引关系。
    groups = parsed[:2] if isinstance(parsed, tuple) else (parsed,)
    changed = sum(_clean_parsed_chunks(items) for items in groups)
    if changed:
        logger.warning("已修复分块正文异常字符 document_id=%s chunks=%s", snapshot.document_id, changed)
    return enforce_input_limits(parsed, snapshot.parser_config)


def _base_metadata(snapshot: ParseDocumentSnapshot, sort_id: int) -> dict[str, Any]:
    return {
        "file_id": str(snapshot.file_id),
        "file_name": snapshot.source_file_name,
        "file_created_at": snapshot.file_created_at_ms,
        "document_id": str(snapshot.document_id),
        "knowledge_id": str(snapshot.knowledge_id),
        "sort_id": sort_id,
        "status": 1,
    }


def _chunk_requires_vector(chunk: DocumentChunk) -> bool:
    return (chunk.metadata or {}).get("chunk_type", "chunk") not in (NON_VECTORIZED_CHUNK_TYPES)


def _prioritize_vectorized_chunks(chunks: list[DocumentChunk]) -> list[DocumentChunk]:
    vectorized = [chunk for chunk in chunks if _chunk_requires_vector(chunk)]
    non_vectorized = [chunk for chunk in chunks if not _chunk_requires_vector(chunk)]
    return vectorized + non_vectorized


def _parent_child_chunks(
    snapshot: ParseDocumentSnapshot,
    child_result: list[dict],
    parent_result: list[dict],
    parent_id_map: dict[int, int],
) -> list[DocumentChunk]:
    parent_chunks: list[DocumentChunk] = []
    parent_doc_ids: dict[int, str] = {}
    for index, item in enumerate(parent_result):
        parent_doc_id = uuid.uuid4().hex
        parent_doc_ids[index] = parent_doc_id
        metadata = {
            **_base_metadata(snapshot, index),
            "doc_id": parent_doc_id,
            "chunk_type": "parent",
        }
        parent_chunks.append(
            DocumentChunk(
                page_content=item["content_with_weight"],
                metadata=merge_parser_metadata(metadata, item),
            )
        )

    child_chunks: list[DocumentChunk] = []
    for index, item in enumerate(child_result):
        metadata = {
            **_base_metadata(snapshot, index),
            "doc_id": uuid.uuid4().hex,
            "chunk_type": "child",
            "parent_id": parent_doc_ids.get(parent_id_map.get(index), ""),
        }
        child_chunks.append(
            DocumentChunk(
                page_content=item["content_with_weight"],
                metadata=merge_parser_metadata(metadata, item),
            )
        )
    return _prioritize_vectorized_chunks(parent_chunks + child_chunks)


def _model_name(model: Any) -> str:
    direct = getattr(model, "model_name", None)
    if direct:
        return str(direct)
    # 远端壳无配置对象：以配置 id 作为缓存指纹（同名不同配置也必须区分）
    return str(getattr(model, "config_id", "unknown"))


def _fit_qa_messages(system_prompt: str, content: str, max_length: int) -> tuple[str, str]:
    system_count = num_tokens_from_string(system_prompt)
    content_count = num_tokens_from_string(content)
    if system_count + content_count < max_length:
        return system_prompt, content
    if system_count / max(system_count + content_count, 1) > 0.8:
        return truncate(system_prompt, max_length - content_count), content
    return system_prompt, truncate(content, max_length - content_count)


def _response_text(response: Any) -> str:
    if isinstance(response, tuple):
        response = response[0]
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(block.get("text", ""))
            for block in content
            if isinstance(block, dict) and block.get("text")
        )
    return str(content or "")


def _parse_qa_pairs(text: str) -> list[dict[str, str]]:
    pairs: list[dict[str, str]] = []
    for line in text.strip().splitlines():
        match = _QA_LINE.match(line.strip())
        if not match:
            continue
        question, answer = match.group(1).strip(), match.group(2).strip()
        if question and answer:
            pairs.append({"question": question, "answer": answer})
    return pairs


def _propose_qa(
    model: Any,
    content: str,
    topn: int,
    custom_prompt: str | None,
) -> list[dict[str, str]]:
    system_prompt = (
        _QA_ENV.from_string(custom_prompt).render(topn=topn) if custom_prompt else _QA_TEMPLATE
    )
    system_prompt, fitted_content = _fit_qa_messages(
        system_prompt,
        content,
        int(getattr(model, "max_length", 8096)),
    )
    if hasattr(model, "chat"):
        response = model.chat(
            system_prompt,
            [{"role": "user", "content": fitted_content}],
            {"temperature": 0.2},
        )
    else:
        response = model.invoke(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": fitted_content},
            ],
            temperature=0.2,
        )
    text = _THINK_PREFIX.sub("", _response_text(response))
    if "**ERROR**" in text:
        return []
    return _parse_qa_pairs(text)


def _generate_qa_map(
    runtime: ProcessRuntime,
    model: Any,
    items: list[dict],
    topn: int,
    custom_prompt: str | None,
    failures: list[str | None],
) -> dict[int, list[dict[str, str]]]:
    redis = runtime.redis.sync_client()
    model_name = _model_name(model)

    def generate(
        index_and_item: tuple[int, dict],
    ) -> tuple[int, list[dict[str, str]] | str | None]:
        index, item = index_and_item
        content = item["content_with_weight"]
        cache_params: dict[str, Any] = {"topn": topn}
        if custom_prompt:
            cache_params["prompt_hash"] = hashlib.md5(custom_prompt.encode()).hexdigest()[:8]
        cached = get_llm_cache(redis, model_name, content, "qa", cache_params)
        if cached:
            if isinstance(cached, bytes):
                cached = cached.decode("utf-8")
            if isinstance(cached, str):
                try:
                    parsed = json.loads(cached)
                except (json.JSONDecodeError, TypeError):
                    parsed = None
                if isinstance(parsed, list):
                    return index, parsed
                return index, _parse_qa_pairs(cached)
            return index, cached if isinstance(cached, list) else []
        try:
            pairs = _propose_qa(model, content, topn, custom_prompt)
        except Exception as exc:  # noqa: BLE001 - one QA chunk is best effort.
            logger.error(
                "Automatic QA generation failed: chunk=%s error_type=%s",
                index,
                type(exc).__name__,
            )
            return index, model_advice(model_progress_reason(exc))
        set_llm_cache(
            redis,
            model_name,
            content,
            json.dumps(pairs, ensure_ascii=False),
            "qa",
            cache_params,
        )
        return index, pairs

    qa_map: dict[int, list[dict[str, str]]] = {}
    indexed_items = list(enumerate(items))
    with ThreadPoolExecutor(max_workers=runtime.settings.auto_questions_max_workers) as executor:
        futures = [executor.submit(copy_context().run, generate, item) for item in indexed_items]
        for future in futures:
            index, pairs = future.result()
            if pairs is None or isinstance(pairs, str):
                failures.append(pairs)
                pairs = []
            qa_map[index] = pairs
    return qa_map


def _auto_qa_chunks(
    runtime: ProcessRuntime,
    snapshot: ParseDocumentSnapshot,
    model: Any,
    items: list[dict],
    topn: int,
    custom_prompt: str | None,
    failures: list[str | None],
) -> list[DocumentChunk]:
    if model is None:
        raise RuntimeError("llm model config is unavailable")
    qa_map = _generate_qa_map(runtime, model, items, topn, custom_prompt, failures)
    source_chunks: list[DocumentChunk] = []
    qa_chunks: list[DocumentChunk] = []
    qa_sort_id = 0
    for index, item in enumerate(items):
        source_chunk_id = uuid.uuid4().hex
        source_metadata = {
            **_base_metadata(snapshot, index),
            "doc_id": source_chunk_id,
            "chunk_type": "source",
        }
        source_chunks.append(
            DocumentChunk(
                page_content=item["content_with_weight"],
                metadata=merge_parser_metadata(source_metadata, item),
            )
        )
        for pair in qa_map.get(index, []):
            qa_metadata = {
                **_base_metadata(snapshot, qa_sort_id),
                "doc_id": uuid.uuid4().hex,
                "chunk_type": "qa",
                "question": pair["question"],
                "answer": pair["answer"],
                "source_chunk_id": source_chunk_id,
            }
            qa_chunks.append(DocumentChunk(page_content=pair["question"], metadata=qa_metadata))
            qa_sort_id += 1
    return _prioritize_vectorized_chunks(source_chunks + qa_chunks)


def _normal_chunks(
    snapshot: ParseDocumentSnapshot,
    items: list[dict],
) -> list[DocumentChunk]:
    chunks = []
    for index, item in enumerate(items):
        metadata = {
            **_base_metadata(snapshot, index),
            "doc_id": uuid.uuid4().hex,
            "chunk_type": "chunk",
        }
        chunks.append(
            DocumentChunk(
                page_content=item["content_with_weight"],
                metadata=merge_parser_metadata(metadata, item),
            )
        )
    return chunks


def _current_graph_config(
    runtime: ProcessRuntime,
    knowledge_id: uuid.UUID,
) -> dict[str, Any] | None:
    with runtime.database.sync_session() as session:
        knowledge = session.get(Knowledge, knowledge_id)
        return to_runtime(knowledge_configuration(knowledge)) if knowledge is not None else None


def process_document(
    runtime: ProcessRuntime,
    file_key: str,
    document_id: str | uuid.UUID,
    file_name: str = "",
    *,
    run: TaskRun,
) -> str:
    """解析文档并提交 PG，ES 及下游交接由持久批次驱动。"""

    progress_lines = [progress_line("已接收文档处理任务")]
    empty_file = False
    failure_stage = "读取文档配置"
    failure_hint = None
    parser_hint = None
    document_label = file_name or str(document_id)
    normalized_document_id: uuid.UUID | None = None
    all_chunks: list[DocumentChunk] = []
    batch = batch_identity("parse", run.context.task_id)
    tracking = ExitStack()
    try:
        normalized_document_id = uuid.UUID(str(document_id))
        started = start_batch(
            runtime, normalized_document_id, batch, "replace", merge_progress(None, progress_lines)
        )
        if started is None:
            run.finish(BusinessOutcome.SUCCESS)
            return "Document source already committed."
        recorder = tracking.enter_context(recording(runtime, started.attempt))
        note(inputs={"文件类型": file_name})
        with run.stage("load_snapshot"):
            note(inputs={"文件类型": file_name})
            snapshot = _load_snapshot(
                runtime,
                normalized_document_id,
                file_name,
            )
            note(outputs={
                "启用父子分块": snapshot.parent_child_mode,
                "启用向量索引": snapshot.rag_enabled,
            })
        note(inputs={"启用父子分块": snapshot.parent_child_mode,
                     "启用向量索引": snapshot.rag_enabled})
        document_label = snapshot.file_name or str(normalized_document_id)
        run.progress(
            stage="load_snapshot", fraction=None, detail="document_models_resolved",
            display_message=json.dumps({
                kind: {"id": str(model_id) if model_id else None,
                       "source": snapshot.model_sources.get(kind)}
                for kind, model_id in (("vision", snapshot.image2text_id),
                                       ("audio", snapshot.audio2text_id),
                                       ("video", snapshot.video2text_id))
            }),
        )
        failure_stage = "检查解析配置"
        with run.stage("preflight"):
            note(inputs={"文件类型": snapshot.file_name})
            preflight = _preflight_document(runtime, snapshot, file_key)
            note(outputs={
                "问题数上限": preflight.auto_questions_topn,
                "启用多模态": preflight.vision_model is not None,
            })
        if _should_abort(runtime, normalized_document_id):
            raise _ParseAborted

        failure_stage = "读取源文件"
        with run.stage("download_file"):
            note(inputs={"文件类型": snapshot.file_name})
            file_binary = _download_file(runtime, file_key)
            note(outputs={"实际字节数": len(file_binary or b""), "是否为空": not file_binary},
                 result=None if file_binary else "failure",
                 code=None if file_binary else "KB_DOC_EMPTY")
        if not file_binary:
            empty_file = True
            failure_hint = "源文件为空，请检查文件后重新上传"
            raise OSError(f"Downloaded empty file from storage: {file_key}")
        with run.stage("estimate_pages"):
            note(inputs={"实际字节数": len(file_binary), "页数上限": runtime.settings.max_document_pages})
            estimated_pages = _estimate_pages(snapshot.file_name, file_binary)
            over_limit = estimated_pages is not None and estimated_pages > runtime.settings.max_document_pages
            note(outputs={"估算页数": estimated_pages, "超出上限": over_limit},
                 result="failure" if over_limit else None,
                 code="KB_DOC_PAGE_LIMIT_EXCEEDED" if over_limit else None)
        if estimated_pages is not None and estimated_pages > runtime.settings.max_document_pages:
            progress_lines.append(progress_line(
                f"文档共 {estimated_pages} 页，超过 {runtime.settings.max_document_pages} 页的上限，请拆分后上传"
            ))
            fail_batch(runtime, normalized_document_id, batch, merge_progress(None, progress_lines),
                       code="KB_DOC_PAGE_LIMIT_EXCEEDED")
            run.finish(
                BusinessOutcome.FAILURE,
                error_code="KB_DOC_PAGE_LIMIT_EXCEEDED",
                detail="page_limit_exceeded",
            )
            return f"parse document '{document_label}' failed: page limit exceeded"

        pages = f"，共 {estimated_pages} 页" if estimated_pages else ""

        def progress_callback(prog=None, msg=None):
            nonlocal parser_hint
            text = f"正在解析文档{pages}" if msg == "Start to parse." else _parser_message(msg)
            if text and text.startswith("Word 文档暂时无法解析"):
                parser_hint = text
            display_message = progress_line(text) if text else None
            if display_message and msg != "Start to parse." and text != parser_hint:
                progress_lines.append(display_message)
            fraction = (
                float(prog)
                if isinstance(prog, (int, float))
                and not isinstance(prog, bool)
                and 0.0 <= float(prog) <= 1.0
                else None
            )
            run.progress(
                stage="parse",
                fraction=fraction,
                detail="parser_progress",
                display_message=display_message,
                force=fraction in {0.8, 1.0},
            )

        if _should_abort(runtime, normalized_document_id):
            raise _ParseAborted
        failure_stage = "解析文档"
        progress_lines.append(progress_line(f"开始解析文档{pages}"))
        with run.stage("parse"):
            note(inputs={"文件类型": snapshot.file_name, "实际字节数": len(file_binary),
                         "估算页数": estimated_pages})
            try:
                parsed = parse_document_chunks(
                    runtime, snapshot, file_binary, progress_callback, preflight.vision_model,
                    on_source_parsed=recorder.parsed,
                )
                recorder.parsed()
                note(outputs={"分块数": len(parsed[0] if snapshot.parent_child_mode else parsed)})
            finally:
                recorder.flush_media()
        if snapshot.parent_child_mode:
            child_result, parent_result, parent_id_map = parsed
            if isinstance(child_result, GroupedChildChunks):
                validate_parent_child_result(
                    child_result,
                    parent_result,
                    parent_id_map,
                    str(snapshot.parser_config.get("parent_chunk_mode") or "paragraph"),
                )
        else:
            child_result = parsed
            parent_result = []
            parent_id_map = {}

        if _should_abort(runtime, normalized_document_id):
            raise _ParseAborted
        total_chunks = len(child_result)
        failure_stage = "生成分块"
        with run.stage("prepare_chunks"):
            note(inputs={"启用父子分块": snapshot.parent_child_mode,
                         "长度单位": "字符" if "max_chars" in snapshot.parser_config else "Token",
                         "目标长度": snapshot.parser_config.get("max_chars")
                         or snapshot.parser_config.get("chunk_token_num"),
                         "重叠长度": snapshot.parser_config.get(
                             "overlap_chars", snapshot.parser_config.get("chunk_overlap")
                         )},
                 outputs={"子分块数": total_chunks, "父分块数": len(parent_result)})
            # 空批次一旦提交会替换旧分块，并触发索引完成和下游交接。
            if not total_chunks:
                failure_hint = parser_hint or "未提取到可用内容，请检查原文件是否有正文，或调整解析设置后重试"
                if not parser_hint and snapshot.file_name.lower().endswith(".pdf"):
                    failure_hint = "未提取到有效内容。如果是扫描件，请选择支持文字识别的解析方式后重试"
                raise ValueError("文档解析结果为空")
            if parser_hint:
                progress_lines.append(progress_line(parser_hint))
            if snapshot.parent_child_mode:
                progress_lines.append(progress_line(
                    f"已生成 {len(parent_result)} 个父分块、{total_chunks} 个子分块"
                ))
            else:
                progress_lines.append(progress_line(f"已生成 {total_chunks} 个分块"))
            if snapshot.parent_child_mode:
                all_chunks = _parent_child_chunks(snapshot, child_result, parent_result, parent_id_map)
            elif preflight.auto_questions_topn:
                failure_stage = "生成问答"
                progress_lines.append(progress_line("开始根据文档生成问答"))
                qa_failures: list[str | None] = []
                with run.stage("generate_qa"):
                    note(inputs={"分块数": total_chunks, "问题数上限": preflight.auto_questions_topn})
                    all_chunks = _auto_qa_chunks(
                        runtime, snapshot, preflight.chat_model, child_result,
                        preflight.auto_questions_topn, snapshot.parser_config.get("qa_prompt"),
                        qa_failures,
                    )
                    note(result="partial_failure" if qa_failures else "generated",
                         outputs={"生成问答数": len(all_chunks) - total_chunks,
                                  "失败数": len(qa_failures)})
                qa_count = len(all_chunks) - total_chunks
                summary = f"已生成 {qa_count} 组问答" if qa_count else "未生成问答"
                if qa_failures:
                    advice = next((hint for hint in qa_failures if hint), None)
                    summary = f"{len(qa_failures)} 个分块未能生成问答"
                    if qa_count:
                        summary += f"，其余分块已生成 {qa_count} 组问答"
                    if advice:
                        summary += f"。{advice}"
                progress_lines.append(progress_line(summary))
            else:
                all_chunks = _normal_chunks(snapshot, child_result)
            note(outputs={"分块数": len(all_chunks)})
        if _should_abort(runtime, normalized_document_id):
            raise _ParseAborted
        handoffs = ["wiki"] if started.wiki else []
        graph_config = _current_graph_config(runtime, snapshot.knowledge_id)
        if (
            graph_config is not None and is_graph_enabled(graph_config)
            and resolve_graph_pipeline(graph_config) is GraphPipeline.EVIDENCE
        ):
            handoffs.append("graph")
        failure_stage = "保存分块"
        progress_lines.append(progress_line("开始建立检索索引" if snapshot.rag_enabled else "开始保存分块"))
        with run.stage("persist_chunks"):
            note(inputs={"待写入数": len(all_chunks), "需要索引": snapshot.rag_enabled})
            persist_batch(runtime, normalized_document_id, batch, all_chunks,
                          message=merge_progress(None, progress_lines), handoffs=handoffs,
                          media_enabled=preflight.vision_model is not None)
            note(result="saved", outputs={"已保存数": len(all_chunks)})
        note(outputs={"需要索引": snapshot.rag_enabled})
        run.finish(
            BusinessOutcome.SUCCESS,
            counts={"chunks": total_chunks},
        )
        return f"parse document '{snapshot.source_file_name}' stored successfully."
    except Exception as exc:  # noqa: BLE001 - task returns a legacy failure string.
        from ..rag.wiki.config import WikiSuperseded

        aborted = isinstance(exc, (_ParseAborted, BatchSuperseded, WikiSuperseded))
        if aborted:
            note(result="superseded" if isinstance(exc, (BatchSuperseded, WikiSuperseded))
                 else "aborted")
            logger.info("Document parsing aborted: document=%s", normalized_document_id)
            run.finish(
                BusinessOutcome.ABORTED,
                error_code="KB_DOC_PARSE_ABORTED",
                detail="document_deleted_or_cancelled",
            )
            return f"parse document '{document_label}' aborted (deleted or cancelled)."
        logger.error(
            "Document parsing failed: document=%s error_type=%s",
            normalized_document_id or document_id,
            type(exc).__name__,
        )
        advice = model_advice(model_progress_reason(exc))
        message = failure_hint or _parse_failure_hint(exc) or failure(failure_stage, advice)
        progress_lines.append(progress_line(message))
        error_code = _failure_code(exc, empty_file)
        if normalized_document_id is not None:
            try:

                fail_batch(
                    runtime, normalized_document_id, batch, merge_progress(None, progress_lines),
                    code=error_code,
                )
            except Exception as state_exc:  # noqa: BLE001 - preserve task result.
                logger.warning(
                    "Failed to persist parse failure state: document=%s error_type=%s",
                    normalized_document_id,
                    type(state_exc).__name__,
                )
        run.finish(
            BusinessOutcome.FAILURE,
            error_code=error_code,
            exc=exc,
        )
        return f"parse document '{document_label}' failed."
    finally:
        tracking.close()
        with run.stage("cleanup"):
            _clear_parse_state(runtime, normalized_document_id or document_id)


__all__ = ["ParseDocumentSnapshot", "process_document"]
