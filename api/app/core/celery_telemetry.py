"""Instrument owned queues only: this process also hosts unrelated workers."""
from __future__ import annotations

import os

_QUEUES = frozenset({
    'workflow_trigger_tasks', 'notification_state_tasks', 'subscription_state_tasks',
    'subscription_email_tasks', 'connector_file_tasks', 'platform_audit_tasks',
})


def _publish(routing_key=None, **kwargs):
    if routing_key in _QUEUES:
        from observability_core.celery_p0 import _publish as inject
        inject(**kwargs)


def _consume(task, **kwargs):
    if (task.request.delivery_info or {}).get('routing_key') in _QUEUES:
        from observability_core.celery_p0 import _start
        _start(task, **kwargs)


def _complete(task, **kwargs):
    if (task.request.delivery_info or {}).get('routing_key') in _QUEUES:
        from observability_core.celery_p0 import _finish
        _finish(task, **kwargs)


def install():
    if os.getenv('OTEL_SDK_DISABLED', '').lower() == 'true':
        return
    try:
        from opentelemetry import trace  # noqa: F401
        from observability_core import celery_p0  # noqa: F401
    except ImportError:
        return
    from celery import signals
    signals.before_task_publish.connect(_publish)
    signals.task_prerun.connect(_consume)
    signals.task_postrun.connect(_complete)
