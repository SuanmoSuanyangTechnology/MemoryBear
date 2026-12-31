"""文档调用明细。上下文限定在本轮业务内，SDK 异常与业务异常分开处理。"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from hashlib import sha256
from threading import Lock
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ..application.config import KnowledgeSettings
from .summary import MODEL_PATTERN, Summary, identifier, mode_for, process_identity, span_id

if TYPE_CHECKING:
    from redbear_model.runtime.remote import InvokeUsageFrame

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
VERDICTS = {
    "failure": "入库失败",
    "success": "处理成功",
    "post_failure": "已入库，后处理失败",
    "partial_failure": "已入库，后处理部分失败",
    "cancelled": "已取消",
    "superseded": "已被新轮次替换",
}


@dataclass(frozen=True)
class Parent:
    trace_id: str
    span_id: str

    @property
    def header(self) -> str:
        return f"00-{self.trace_id}-{self.span_id}-01"


@dataclass(frozen=True)
class Interval:
    """从业务回执取时间，不用异步上报线程的执行耗时。"""

    label: str
    span_id: str
    start: datetime | None
    end: datetime | None
    root: bool = False


@dataclass(frozen=True)
class Link:
    service: DocumentTelemetry
    parent: Parent
    stage: str | None = None
    attempt: int | None = None
    run_id: uuid.UUID | None = None
    kb_id: uuid.UUID | None = None
    task_id: str | None = None
    shared: bool = False
    node: Observation | None = None
    source: Observation | None = None


@dataclass
class Observation:
    span: Any
    summary: Summary
    metadata: dict
    _guard: Lock = field(default_factory=Lock)
    models: dict[str, str] = field(default_factory=dict)
    batch_number: Future | None = None
    end_time: int | None = None

    def expect_child(self):
        # 部分多模态调用由复制了上下文的并行任务发出。
        with self._guard:
            self.metadata["child_count"] = self.metadata.get("child_count", 0) + 1

    @property
    def trace_id(self):
        return self.span.trace_id

    @property
    def id(self):
        return self.span.id

    def record(self, **kwargs):
        try:
            self.summary.annotate(**kwargs)
        except Exception as exc:
            _failure("提取摘要", exc)

    def correlate(self, run_id, task_id=None):
        if run_id:
            self.metadata["run_ref"] = sha256(str(run_id).encode()).hexdigest()[:20]
        if identifier(task_id):
            self.metadata["task_id"] = task_id

    def add_tokens(self, usage: dict) -> None:
        if self.summary.mode == "off":
            return
        with self._guard:
            for key, label in (("input", "输入Token"), ("output", "输出Token")):
                n = usage.get(key)
                if type(n) is int and 0 <= n < 2**53:
                    self.summary.outputs[label] = self.summary.outputs.get(label, 0) + n
                    self.summary.outputs["总Token"] = self.summary.outputs.get("总Token", 0) + n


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
        self.on_measure: Callable[..., Future | None] | None = None
        self.on_missing_post_result: Callable[[uuid.UUID, int, str], None] | None = None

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

                    from .langfuse_spans import DocumentIds, DocumentSpans

                    cfg = self.settings
                    self._provider = TracerProvider(
                        resource=Resource({"service.name": "mem-knowledge"}),
                        id_generator=DocumentIds(),
                    )
                    client = Langfuse(
                        public_key=cfg.langfuse_public_key.get_secret_value(),
                        secret_key=cfg.langfuse_secret_key.get_secret_value(),
                        base_url=cfg.langfuse_host.rstrip("/"),
                        tracer_provider=self._provider,
                        additional_headers={"x-langfuse-ingestion-version": "4"},
                        timeout=3,
                        flush_at=32,
                        flush_interval=2,
                    )
                    self._client = DocumentSpans(
                        self._provider, client, cfg.langfuse_public_key.get_secret_value()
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

    def measure(self, trace_id: str, kind: str, **values) -> Future | None:
        if self.on_measure:
            try:
                return self.on_measure(trace_id, kind, values)
            except Exception as exc:
                _failure("记录轮次用量", exc)
        return None

    def begin(
        self,
        name: str,
        *,
        parent: Parent | None = None,
        stage: str | None = None,
        attempt: int | None = None,
        count: int | None = None,
        model: str | None = None,
        link: Link | None = None,
        inputs: dict | None = None,
        verdict: str | None = None,
        interval: Interval | None = None,
    ) -> Observation | None:
        label = OBSERVATION_LABELS.get(name)
        if name == "index.write":
            # 只在 Langfuse 展开，管理端沿用原调用白名单。
            label = "写入检索索引"
        if name == "document.outcome" and verdict in VERDICTS:
            label = "本轮结果 · " + VERDICTS[verdict]
        if interval:
            label = interval.label
        if label is None:
            return None
        client = self._get_client()
        if client is None:
            return None
        try:
            if link and link.node:
                link.node.expect_child()
            metadata = {
                "node": name,
                "role": self.settings.kb_process_role,
                **process_identity(),
            }
            if stage in STAGE_LABELS:
                metadata["stage"] = STAGE_LABELS[stage]
            if attempt is not None:
                metadata["attempt"] = attempt
            if count is not None:
                metadata["count"] = count
            kb_id = link.kb_id if link and not link.shared else None
            detail = Summary(mode_for(self.settings, kb_id))
            if detail.mode != "off":
                detail.inputs["环节"] = label
                detail.annotate(inputs={"尝试次数": attempt, "批量条数": count})
                detail.annotate(inputs=inputs)
            if link and link.shared:
                metadata["shared"] = True
            if verdict in VERDICTS:
                metadata["verdict"] = VERDICTS[verdict]
            # 不继承 Web 请求、其他任务的 OTel baggage 和自动采集字段。
            context = (
                {"trace_id": parent.trace_id, "parent_span_id": parent.span_id} if parent else None
            )
            values = detail.inputs.copy() if detail.mode != "off" else None
            end_time = None
            if interval and parent:
                from .langfuse_spans import nanoseconds

                if interval.start and interval.end and interval.end >= interval.start:
                    start_time = nanoseconds(interval.start)
                    end_time = nanoseconds(interval.end)
                else:
                    # 缺少可信边界时仅记结论时间点，不能推算业务耗时。
                    start_time = end_time = time.time_ns()
                    metadata["timing_unavailable"] = True
                span = Context().run(
                    client.start,
                    label,
                    parent.trace_id,
                    parent=None if interval.root else parent.span_id,
                    fixed_id=interval.span_id,
                    start=start_time,
                    input=values,
                    metadata=metadata,
                )
            else:
                span = Context().run(
                    client.start_observation,
                    name=label,
                    trace_context=context,
                    as_type="generation" if model else "span",
                    input=values,
                    metadata=metadata,
                    model=model,
                )
            if not int(span.trace_id, 16) or not int(span.id, 16):
                span.end()
                return None
            node = Observation(span, detail, metadata, end_time=end_time)
            if link:
                node.correlate(link.run_id, link.task_id)
            if name == "document.register" and detail.mode != "off":
                self.measure(
                    span.trace_id,
                    "register",
                    operation=detail.inputs.get("操作"),
                    file_type=detail.inputs.get("文件类型"),
                )
            elif (
                name == "document.index"
                and count is not None
                and parent
                and parent.span_id == span_id(parent.trace_id, "index")
            ):
                node.batch_number = self.measure(span.trace_id, "batch", count=count)
            return node
        except Exception as exc:
            _failure("开始", exc)
            return None


def finish(
    span: Observation | None,
    *,
    failed: bool = False,
    usage: dict | None = None,
    result: str | None = None,
    code: str | None = None,
    exc: BaseException | None = None,
) -> bool:
    if span is None:
        return False
    try:
        span.record(result="failure" if failed else result, code=code, exc=exc)
        span.metadata["outcome"] = span.summary.result
        if span.summary.result in {"failure", "partial_failure", "retry"}:
            for key, label in (("upstream_trace_id", "上游请求标识"), ("attempt", "尝试次数")):
                value = span.metadata.get(key)
                if value is not None and span.summary.mode != "off":
                    span.summary.outputs.setdefault(label, value)
        if span.summary.code:
            span.metadata["error_code"] = span.summary.code
        if span.batch_number is not None and not span.batch_number.done():
            # 批号在上报线程分配。保留业务的实际结束时刻，不等待 Redis。
            span.end_time = time.time_ns()
            span.batch_number.add_done_callback(lambda _: _end_batch(span))
        else:
            _send(span, usage)
        return True
    except Exception as error:
        _failure("更新", error)
        return False


def _end_batch(span: Observation) -> None:
    try:
        _send(span, None)
    except Exception as exc:
        _failure("结束索引批次", exc)


def _send(span: Observation, usage: dict | None) -> None:
    try:
        fields = {}
        if span.batch_number is not None:
            number = span.batch_number.result()
            if number is not None:
                label = f"第 {number} 批 · {span.metadata['count']} 条"
                fields["name"] = label
                span.metadata["batch_number"] = number
                if span.summary.mode != "off":
                    span.summary.inputs["批次序号"] = number
        span.span.update(metadata=span.metadata, **span.summary.fields(), **fields, **(usage or {}))
    finally:
        if span.end_time is None:
            span.span.end()
        else:
            span.span.end(end_time=span.end_time)


def note(*, inputs=None, outputs=None, result=None, code=None, exc=None) -> None:
    """只记录显式传入的数量、枚举和结果，禁止自动序列化业务对象。"""
    link = _current.get()
    if link and link.node:
        link.node.record(inputs=inputs, outputs=outputs, result=result, code=code, exc=exc)


def model_request_id() -> str | None:
    """无 HTTP 请求上下文的后台线程也让模型服务收到相同的关联标识。"""
    link = _current.get()
    return uuid.uuid4().hex if link and link.node else None


def resolved_model(config_id: uuid.UUID, name: str | None) -> None:
    """只复用本次处理已解析的模型名，失败时不额外查询模型配置。"""
    link = _current.get()
    if not link or not link.node or not isinstance(config_id, uuid.UUID):
        return
    node = link.node
    key = str(config_id)
    with node._guard:
        if isinstance(name, str) and MODEL_PATTERN.fullmatch(name):
            node.models[key] = name
            node.record(inputs={"模型": name})
        if node.summary.mode != "off":
            node.summary.inputs["模型配置标识"] = key


def source_result(outcome, error_code, counts, exc) -> None:
    link = _current.get()
    if not link or not link.source:
        return
    if link.source.summary.result == "superseded":
        return
    failed = (counts or {}).get("failed")
    result = (
        "partial_failure"
        if outcome == "success" and failed
        else ("source_done" if outcome == "success" else outcome)
    )
    link.source.record(
        result=result,
        code=error_code,
        exc=exc,
        outputs={"分块数": (counts or {}).get("chunks"), "失败数": failed},
    )


@contextmanager
def observe(
    link: Link | None,
    name: str,
    *,
    count: int | None = None,
    stage: str | None = None,
    inputs: dict | None = None,
):
    if not link:
        yield None
        return
    stage = stage or link.stage
    span = link.service.begin(
        name,
        parent=link.parent,
        stage=stage,
        attempt=link.attempt,
        count=count,
        link=link,
        inputs=inputs,
    )
    if not span:
        yield None
        return
    token = _current.set(
        replace(
            link,
            parent=Parent(span.trace_id, span.id),
            stage=stage,
            node=span,
            source=span if name == "document.process" else link.source,
        )
    )
    try:
        yield span
    except BaseException as exc:
        kind = type(exc).__name__
        if kind in {"BatchSuperseded", "WikiSuperseded"}:
            span.record(result="superseded")
        elif kind in {"CancelledError", "GeneratorExit", "_ParseAborted", "DocumentTaskAborted"}:
            span.record(result="aborted")
        elif kind in {"Retry", "WikiDeferred"}:
            span.record(result="retry", code=getattr(exc, "code", None))
        else:
            span.record(result="failure", code=getattr(exc, "code", None), exc=exc)
        raise
    finally:
        _current.reset(token)
        finish(span)


def index_write(count: int):
    """仅在已关联的索引批次内记录真实写入，不采集正文、向量或 ES 请求。"""
    link = _current.get()
    if not count or not link or not link.node or link.node.metadata.get("node") != "document.index":
        link = None
    return observe(link, "index.write", count=count)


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
    return Link(
        runtime.document_telemetry,
        parent,
        "parse",
        attempt.number,
        attempt.run_id,
        attempt.kb_id,
        attempt.task_id,
    )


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


def _model_input(params: dict, stream) -> dict:
    """只统计已经过业务过滤的实际请求，避免重复序列化或复制消息。"""
    values = {"流式": stream}
    texts = params.get("input")
    if isinstance(texts, list):
        values["文本条数"] = len(texts)
        values["输入字符数"] = sum(len(t) for t in texts if isinstance(t, str))
        if texts:
            values["预览"] = texts[0]
    blocks = params.get("contents")
    if isinstance(blocks, list):
        values["图片数"] = sum(b.get("type") == "image" for b in blocks if isinstance(b, dict))
        values["文本条数"] = sum(b.get("type") == "text" for b in blocks if isinstance(b, dict))
    messages = params.get("messages")
    if isinstance(messages, list):
        values["消息数"] = len(messages)
        values["输入字符数"] = sum(
            len(m["content"])
            for m in messages
            if isinstance(m, dict) and isinstance(m.get("content"), str)
        )
        if messages and isinstance(messages[-1], dict) and messages[-1].get("role") == "user":
            values["预览"] = messages[-1].get("content")
    if isinstance(params.get("audio"), dict):
        values["音频数"] = 1
    return values


class Generation:
    """模型级统计。流式只累加长度，实际用量来自上游，不参与计费。"""

    def __init__(self, request, target=None):
        self.span = None
        self.usage: dict[str, Any] = {}
        self.characters = 0
        self.expected = None
        self.streaming = getattr(request, "stream", None)
        kind = getattr(getattr(request, "type", None), "value", None)
        callback = _embedding.get() if kind == "embedding" else None
        self._after_embedding = callback if callback and callback(True) else None
        link = _current.get()
        if not link or kind not in _MODEL_LABELS:
            return
        try:
            params = getattr(request, "params", None) or {}
            if kind == "embedding" and isinstance(params.get("input"), list):
                self.expected = len(params["input"])
            config = str(request.config_id)
            model = link.node.models.get(config) if link.node else None
            self.span = link.service.begin(
                "model." + kind,
                link=link,
                parent=link.parent,
                stage=link.stage,
                attempt=link.attempt,
                model=model or config,
                inputs=_model_input(params, self.streaming) if link.service.enabled else None,
            )
            upstream = identifier(getattr(target, "trace_id", None))
            if self.span and upstream:
                self.span.metadata["upstream_trace_id"] = upstream
            if self.span and self.span.summary.mode != "off":
                if identifier(config):
                    self.span.summary.inputs["模型配置标识"] = config
                if model:
                    self.span.record(inputs={"模型": model})
        except Exception as exc:
            _failure("提取模型信息", exc)

    def _result(self, data: dict) -> None:
        outputs = {}
        vectors = data.get("vectors")
        if isinstance(vectors, list):
            outputs["向量数"] = len(vectors)
            if vectors and isinstance(vectors[0], list):
                outputs["向量维度"] = len(vectors[0])
            if self.expected is not None and len(vectors) != self.expected:
                self.span.record(result="failure", code="KB_MODEL_RESULT_INVALID")
        elif isinstance(data.get("vector"), (tuple, list)):
            outputs.update({"向量数": 1, "向量维度": len(data["vector"])})
        if isinstance(data.get("tracks"), list):
            outputs["音轨数"] = len(data["tracks"])
        content = data.get("content", data.get("text"))
        meta = data.get("response_metadata") or {}
        if isinstance(content, str):
            self.characters += len(content)
            outputs["输出字符数"] = self.characters
            if self.streaming is False:
                outputs["预览"] = content
        if not isinstance(meta, dict):
            meta = {}
        outputs["结束原因"] = data.get("finish_reason") or meta.get("finish_reason")
        raw = data.get("usage_metadata") or data.get("usage") or meta.get("token_usage") or data
        if isinstance(raw, dict):
            for key, alt, label in (
                ("input", "prompt_tokens", "输入Token"),
                ("output", "completion_tokens", "输出Token"),
            ):
                n = raw.get(key + "_tokens", raw.get(alt))
                if type(n) is int and 0 <= n < 2**53:
                    self.usage.setdefault("usage_details", {})[key] = n
                    outputs[label] = n
        model = data.get("model_name") or meta.get("model_name")
        if isinstance(model, str) and MODEL_PATTERN.fullmatch(model):
            self.usage["model"] = model
            self.span.record(inputs={"模型": model})
        self.span.record(outputs=outputs)

    def _usage_event(self, event: dict, *, fallback: bool) -> None:
        # 不透传计量事件中的租户、渠道或原始报文。使用事件标识区分同一请求内的多次调用。
        if event_id := identifier(event.get("event_id")):
            self.span.metadata["usage_event_id"] = event_id
        if not fallback:
            # 流式用量帧维持原有提取规则，最终帧可覆盖先前的分片统计。
            self._result(event)
            return
        existing = self.usage.get("usage_details", {})
        extra = {}
        for key in ("input", "output"):
            value = event.get(key + "_tokens")
            # 文本向量化没有输出 Token，未计量时的默认 0 也不能作为实测值。
            if key in existing or (self.expected is not None and value == 0):
                continue
            extra[key + "_tokens"] = value
        if "model" not in self.usage:
            extra["model_name"] = event.get("model_name")
        self._result(extra)

    def capture(self, value: Any, *, usage: InvokeUsageFrame | None = None) -> None:
        if self.span is None:
            return
        try:
            status = getattr(value, "status", None)
            if status in {"cancelled", "canceled"}:
                self.span.record(result="aborted")
            elif status == "fallback_succeeded":
                self.span.record(outputs={"使用备用模型": True})
            elif status is not None and status != "ok":
                self.span.record(result="failure", code="KB_MODEL_INVOKE_FAILED")
            event = getattr(value, "event", None)
            if isinstance(event, dict):
                self._usage_event(event, fallback=False)
                return
            data = getattr(value, "message", None)
            if data is None:
                data = getattr(value, "data", value)
            if isinstance(data, dict):
                self._result(data)
            if usage is not None:
                # 非流式结果和独立用量帧描述同一次调用，按字段补缺，不重复累加。
                self._usage_event(usage.event, fallback=True)
        except Exception as exc:
            _failure("提取模型统计", exc)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._after_embedding:
            self._after_embedding(False)
        result = None
        code = None
        if exc_type is not None:
            if exc_type.__name__ in {
                "CancelledError",
                "GeneratorExit",
                "RemoteInvokeCancelledError",
            }:
                result = "aborted"
            else:
                result, code = "failure", "KB_MODEL_INVOKE_FAILED"
        finish(self.span, result=result, usage=self.usage, code=code, exc=exc if code else None)
        if self.span:
            try:
                details = self.usage.get("usage_details", {})
                if link := _current.get():
                    if link.node and link.node.metadata.get("node") == "document.index":
                        link.node.add_tokens(details)
                    link.service.measure(
                        self.span.trace_id,
                        "usage",
                        event=self.span.metadata.get("usage_event_id") or self.span.id,
                        usage=details,
                        indexing=link.stage == "indexing",
                    )
            except Exception as error:
                _failure("汇总模型用量", error)
