"""文档调用明细。上下文限定在本轮业务内，SDK 异常与业务异常分开处理。"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass
from threading import Lock
from typing import Any
from urllib.parse import urlsplit

from ..application.config import KnowledgeSettings

logger = logging.getLogger(__name__)
# 内部仍使用稳定事件编码。只在 Langfuse 上报边界使用固定中文名称。
_STEP_LABELS = {
    "load_snapshot": "读取文档配置",
    "preflight": "检查解析条件",
    "download_file": "下载源文件",
    "estimate_pages": "估算文档页数",
    "parse": "解析文档",
    "prepare_chunks": "生成分块",
    "generate_qa": "生成分块问答",
    "persist_chunks": "保存分块",
    "load_document": "读取问答文档",
    "load_contents": "读取问答内容",
    "parse_file": "解析问答文件",
}
_MODEL_LABELS = {
    "embedding": "向量化",
    "llm": "调用语言模型",
    "asr": "音频转写",
    "video": "视频理解",
    "image": "图片识别",
}
OBSERVATION_LABELS = {
    "document.register": "登记并派发文档任务",
    "document.process": "处理文档",
    "document.index": "建立检索索引",
    "wiki.map": "提取 Wiki 内容",
    "wiki.reduce": "生成 Wiki 页面",
    "wiki.faq": "生成常见问答",
    **{f"stage.{code}": label for code, label in _STEP_LABELS.items()},
    **{f"model.{code}": label for code, label in _MODEL_LABELS.items()},
}
STAGE_LABELS = {
    **_STEP_LABELS,
    "indexing": "建立检索索引",
    "multimodal": "多模态处理",
    "chunking": "文档分块",
    "wiki": "生成 Wiki",
    "faq": "生成常见问答",
    "postprocess": "后处理",
}
MODEL_PATTERN = re.compile(r"(?!.*://)[\w./:-]{1,100}")


@dataclass(frozen=True)
class Parent:
    trace_id: str
    span_id: str

    @property
    def header(self) -> str:
        return f"00-{self.trace_id}-{self.span_id}-01"


@dataclass(frozen=True)
class Link:
    service: DocumentTelemetry
    parent: Parent
    stage: str | None = None
    attempt: int | None = None


_current: ContextVar[Link | None] = ContextVar("document_trace", default=None)


def _failure(action: str, exc: Exception) -> None:
    # 第三方错误可能带 URL、模型请求和响应正文。
    logger.warning("文档调用明细%s失败 cause=%s", action, type(exc).__name__)


class DocumentTelemetry:
    """每个进程按需初始化独立 Provider，避免采集全局 HTTP 和数据库调用。"""

    def __init__(self, settings: KnowledgeSettings):
        self.settings = settings
        self._lock = Lock()
        self._initialized = False
        self._client = None
        self._provider = None

    @property
    def enabled(self) -> bool:
        cfg = self.settings
        if (
            not cfg.kb_langfuse_enabled
            or not cfg.langfuse_public_key
            or not cfg.langfuse_secret_key
        ):
            return False
        try:
            host = urlsplit(cfg.langfuse_host)
            return bool(
                host.scheme in {"https", "http"}
                and host.hostname
                and not (host.username or host.password or host.query or host.fragment)
            )
        except ValueError:
            return False

    def _get_client(self):
        if not self.enabled:
            return None
        with self._lock:
            if not self._initialized:
                self._initialized = True
                try:
                    from langfuse import Langfuse
                    from opentelemetry.sdk.resources import Resource
                    from opentelemetry.sdk.trace import TracerProvider

                    cfg = self.settings
                    self._provider = TracerProvider(
                        resource=Resource({"service.name": "mem-knowledge"})
                    )
                    self._client = Langfuse(
                        public_key=cfg.langfuse_public_key.get_secret_value(),
                        secret_key=cfg.langfuse_secret_key.get_secret_value(),
                        base_url=cfg.langfuse_host.rstrip("/"),
                        tracer_provider=self._provider,
                        additional_headers={"x-langfuse-ingestion-version": "4"},
                        timeout=3,
                        flush_at=32,
                        flush_interval=2,
                    )
                except Exception as exc:
                    _failure("初始化", exc)
            return self._client

    def flush(self) -> None:
        if self._provider is not None:
            try:
                self._provider.force_flush(timeout_millis=1500)
            except Exception as exc:
                _failure("刷新", exc)

    def begin(
        self,
        name: str,
        *,
        parent: Parent | None = None,
        stage: str | None = None,
        attempt: int | None = None,
        count: int | None = None,
        model: str | None = None,
    ):
        label = OBSERVATION_LABELS.get(name)
        if label is None:
            return None
        client = self._get_client()
        if client is None:
            return None
        metadata = {
            k: v
            for k, v in {
                "stage": STAGE_LABELS.get(stage) if stage else None,
                "attempt": attempt,
                "count": count,
            }.items()
            if v is not None
        }
        try:
            # 不继承 Web 请求、其他任务的 OTel baggage 和自动采集字段。
            context = (
                {"trace_id": parent.trace_id, "parent_span_id": parent.span_id} if parent else None
            )
            span = Context().run(
                client.start_observation,
                name=label,
                trace_context=context,
                as_type="generation" if model else "span",
                metadata=metadata,
                model=model,
            )
            if not int(span.trace_id, 16) or not int(span.id, 16):
                span.end()
                return None
            return span
        except Exception as exc:
            _failure("开始", exc)
            return None


def finish(span, *, failed: bool = False, usage: dict | None = None) -> None:
    if span is None:
        return
    try:
        if failed:
            span.update(level="ERROR")
        if usage:
            span.update(**usage)
    except Exception as exc:
        _failure("更新", exc)
    finally:
        try:
            span.end()
        except Exception as exc:
            _failure("结束", exc)


@contextmanager
def observe(link: Link | None, name: str, *, count: int | None = None, stage: str | None = None):
    if not link:
        yield
        return
    stage = stage or link.stage
    span = link.service.begin(
        name, parent=link.parent, stage=stage, attempt=link.attempt, count=count
    )
    if not span:
        yield
        return
    token = _current.set(Link(link.service, Parent(span.trace_id, span.id), stage, link.attempt))
    failed = True
    try:
        yield
        failed = False
    finally:
        _current.reset(token)
        finish(span, failed=failed)


def task_stage(name: str):
    link = _current.get() if name in _STEP_LABELS else None
    return observe(link, "stage." + name, stage=name)


def source_link(runtime, attempt) -> Link | None:
    if not attempt or not attempt.trace_id or not attempt.parent_span_id:
        return None
    parent = Parent(attempt.trace_id, attempt.parent_span_id)
    try:
        from celery import current_task

        headers = getattr(getattr(current_task, "request", None), "headers", None) or {}
        if headers.get("traceparent") not in (None, parent.header):
            return None
    except Exception as exc:
        _failure("读取上下文", exc)
        return None
    return Link(runtime.document_telemetry, parent, "parse", attempt.number)


_embedding: ContextVar[Callable[[bool], bool] | None] = ContextVar(
    "document_embedding",
    default=None,
)


@contextmanager
def embedding_callback(callback):
    token = _embedding.set(callback)
    try:
        yield
    finally:
        _embedding.reset(token)


class Generation:
    def __init__(self, request):
        self.span = None
        self.usage: dict[str, Any] = {}
        self.failed = False
        kind = getattr(getattr(request, "type", None), "value", None)
        callback = _embedding.get() if kind == "embedding" else None
        self._after_embedding = callback if callback and callback(True) else None
        link = _current.get()
        if link and kind in _MODEL_LABELS:
            self.span = link.service.begin(
                "model." + kind,
                parent=link.parent,
                stage=link.stage,
                attempt=link.attempt,
                model=str(request.config_id),
            )

    def capture(self, value: Any) -> None:
        if self.span is None:
            return
        try:
            if getattr(value, "status", None) in ("failed", "error", "cancelled"):
                self.failed = True
            data = getattr(value, "event", None) or getattr(value, "data", value)
            if not isinstance(data, dict):
                return
            raw = data.get("usage_metadata") or data.get("usage") or data
            if not isinstance(raw, dict):
                return
            usage = {}
            for key, alt in (("input", "prompt_tokens"), ("output", "completion_tokens")):
                n = raw.get(key + "_tokens", raw.get(alt))
                if type(n) is int and n >= 0:
                    usage[key] = n
            if usage:
                self.usage["usage_details"] = usage
            model = data.get("model_name")
            if isinstance(model, str) and MODEL_PATTERN.fullmatch(model):
                self.usage["model"] = model
        except Exception as exc:
            _failure("提取用量", exc)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._after_embedding:
            self._after_embedding(False)
        finish(self.span, failed=exc_type is not None or self.failed, usage=self.usage)
