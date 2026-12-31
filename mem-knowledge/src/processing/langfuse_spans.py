"""将跨进程的文档轮次和已结算时间映射到 Langfuse 的 OpenTelemetry 记录。"""

from __future__ import annotations

import time
from contextvars import Context as IsolatedContext
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from opentelemetry import baggage, trace
from opentelemetry.context import Context
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator

from .summary import span_id

TRACE_NAME = "文档处理"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_identity: ContextVar[tuple[int, int] | None] = ContextVar("document_span_ids", default=None)


def nanoseconds(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return (value - _EPOCH) // timedelta(microseconds=1) * 1000


class DocumentIds(RandomIdGenerator):
    """仅在创建已预留标识的汇总节点时使用指定 ID，普通调用仍由 SDK 随机分配。"""

    def generate_trace_id(self) -> int:
        ids = _identity.get()
        return ids[0] if ids else super().generate_trace_id()

    def generate_span_id(self) -> int:
        ids = _identity.get()
        return ids[1] if ids else super().generate_span_id()


class Registration:
    """派发前预留整轮标识，登记完成后再确定派发节点归属。未登记的请求独立记录。"""

    def __init__(self, exporter, name: str, fields: dict):
        self.trace_id = uuid4().hex
        self.id = span_id(self.trace_id, "run")
        self._start = time.time_ns()
        self._exporter = exporter
        self._name = name
        self._fields = fields

    def update(self, **fields):
        self._fields.update(fields)

    def end(self):
        bound = self._fields["metadata"].get("run_ref")
        IsolatedContext().run(
            self._exporter.start,
            self._name,
            self.trace_id,
            parent=self.id if bound else None,
            fixed_id=None if bound else self.id,
            start=self._start,
            **self._fields,
        ).end()


class DocumentSpans:
    """仅使用独立 Provider，不从 API 请求或其他 Celery 任务继承追踪信息。"""

    def __init__(self, provider, client, public_key: str):
        from importlib.metadata import version

        self.client = client
        self.tracer = provider.get_tracer(
            "langfuse-sdk", version("langfuse"), attributes={"public_key": public_key}
        )

    def start_observation(self, *, name, trace_context, as_type, model, **fields):
        if not trace_context:
            return Registration(self, name, fields)
        if as_type == "generation":
            fields["model"] = model
        return self.start(
            name, trace_context["trace_id"], parent=trace_context["parent_span_id"], **fields
        )

    def start(self, name, trace_id, *, parent=None, fixed_id=None, start=None, **fields):
        from langfuse import LangfuseGeneration, LangfuseOtelSpanAttributes, LangfuseSpan

        context = Context()
        if parent:
            remote = trace.SpanContext(
                trace_id=int(trace_id, 16),
                span_id=int(parent, 16),
                is_remote=True,
                trace_flags=trace.TraceFlags(trace.TraceFlags.SAMPLED),
            )
            context = trace.set_span_in_context(trace.NonRecordingSpan(remote), context)
            # SDK 用此标识确认上游已有应用根。只在本次创建时设置，不向外部请求注入。
            context = baggage.set_baggage("langfuse_trace_id", trace_id, context=context)
        identity = (int(trace_id, 16), int(fixed_id, 16)) if fixed_id else None
        token = _identity.set(identity)
        try:
            native = self.tracer.start_span(
                name,
                context=context,
                start_time=start,
                attributes={LangfuseOtelSpanAttributes.TRACE_NAME: TRACE_NAME},
            )
        finally:
            _identity.reset(token)
        wrapper = LangfuseGeneration if "model" in fields else LangfuseSpan
        return wrapper(otel_span=native, langfuse_client=self.client, **fields)
