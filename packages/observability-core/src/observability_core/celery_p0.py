"""Opt-in Celery instrumentation for split services, with no hard OTel dependency."""

from __future__ import annotations

import logging
import os
import time
from functools import lru_cache

from .logging import OtelTraceFilter

logger = logging.getLogger(__name__)


class _WorkerFormatter(logging.Formatter):
    """Preserve Celery's task id, task name, colour and exception formatting."""

    def __init__(self, original):
        super().__init__()
        self.original = original or logging.Formatter()

    def format(self, record):
        message = self.original.format(record)
        return f"{message} trace_id={record.trace_id} span_id={record.span_id}"


def _worker_logs(logger, **kwargs):
    for handler in logger.handlers:
        if not any(isinstance(f, OtelTraceFilter) for f in handler.filters):
            handler.addFilter(OtelTraceFilter())
            handler.setFormatter(_WorkerFormatter(handler.formatter))


def _operator_owns_celery():
    try:
        from opentelemetry.instrumentation.celery import CeleryInstrumentor
    except ImportError:
        return False
    return CeleryInstrumentor().is_instrumented_by_opentelemetry


def _publish(headers=None, **kwargs):
    if headers is None:
        return
    # Refresh on every publish, including retries. ETA tasks include intentional delay.
    headers['mb_published_ms'] = time.time_ns() // 1_000_000
    if _operator_owns_celery():
        return
    # Celery protocol v2 passes a mutable header mapping, even for send_task.
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    TraceContextTextMapPropagator().inject(headers)


@lru_cache(maxsize=1)
def _timers(pid):
    from opentelemetry import metrics
    meter = metrics.get_meter(__name__)
    return (meter.create_histogram('memorybear.celery.execution.duration', unit='s'),
            meter.create_histogram('memorybear.celery.queue.duration', unit='s'))


def _start(task, **kwargs):
    request = getattr(task, 'request', None)
    if request is not None:
        request._p0_start = (time.monotonic(), time.time_ns() // 1_000_000)
    if _operator_owns_celery():
        return
    from opentelemetry import context, trace
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    request = task.request
    parent = TraceContextTextMapPropagator().extract(request.headers or {}, context.Context())
    span = trace.get_tracer(__name__).start_span(
        f"run/{task.name}", context=parent, kind=trace.SpanKind.CONSUMER
    )
    # task.request is invocation-local even when several threads run the same task.
    request._p0_trace = (span, context.attach(trace.set_span_in_context(span, parent)))


@lru_cache(maxsize=1)
def _counter(pid):
    # Never reuse a cached parent instrument for a different process.
    from opentelemetry import metrics

    return metrics.get_meter(__name__).create_counter(
        'memorybear.celery.task.executions', unit='{execution}'
    )


def _finish(task, state=None, **kwargs):
    request = task.request
    current = getattr(request, '_p0_trace', None)
    if current is not None:
        from opentelemetry import context, trace

        span, token = current
        del request._p0_trace
        try:
            if state == 'FAILURE':
                span.set_status(trace.StatusCode.ERROR)
        finally:
            context.detach(token)
            span.end()
    if state not in ('SUCCESS', 'FAILURE', 'RETRY'):
        return
    key = (request.delivery_info or {}).get('routing_key')
    queue = key if key in task.app.amqp.queues else 'unknown'
    tags = {'queue': queue, 'task_name': task.name, 'outcome': state.lower()}
    started = getattr(request, '_p0_start', None)
    _counter(os.getpid()).add(1, tags)
    if started is None:
        return
    del request._p0_start
    execution, waiting = _timers(os.getpid())
    execution.record(time.monotonic() - started[0], tags)
    published = (request.headers or {}).get('mb_published_ms')
    if type(published) is int and 0 < published <= started[1]:
        waiting.record((started[1] - published) / 1000, tags)


def _flush(**kwargs):
    # Operator owns provider shutdown. Flush only, with a bounded exit budget.
    from opentelemetry import metrics, trace

    for provider in (trace.get_tracer_provider(), metrics.get_meter_provider()):
        flush = getattr(provider, 'force_flush', None)
        if flush:
            flush(timeout_millis=1000)


def _worker_process(**kwargs):
    # Do not re-run auto_instrumentation.initialize on top of an injected SDK.
    # If there is no SDK at all in the child, use the Operator's configuration.
    from opentelemetry import trace

    if type(trace.get_tracer_provider()) is trace.ProxyTracerProvider:
        try:
            from opentelemetry.instrumentation.auto_instrumentation import initialize
        except ImportError:
            return
        initialize()


def install_celery_p0(*, producer_only=False):
    """Celery signals are process-wide. Register once, from opted-in entrypoints only."""
    if os.environ.get('OTEL_SDK_DISABLED', '').lower() == 'true':
        return
    try:
        from opentelemetry import trace  # noqa: F401
    except ImportError:
        return
    from celery import signals

    signals.before_task_publish.connect(_publish)
    if producer_only:
        return
    signals.after_setup_logger.connect(_worker_logs)
    signals.after_setup_task_logger.connect(_worker_logs)
    signals.worker_process_init.connect(_worker_process)
    signals.task_prerun.connect(_start)
    signals.task_postrun.connect(_finish)
    signals.worker_process_shutdown.connect(_flush)
    signals.worker_shutdown.connect(_flush)
