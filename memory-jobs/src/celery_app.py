"""Celery application shared by workers, beat and producers.

The whole service is synchronous by design: tasks call blocking SQLAlchemy /
redis-py / elasticsearch-py / neo4j clients and never need to bridge an asyncio
event loop. That removes Celery's asyncio/fork interaction problems entirely.
"""

from __future__ import annotations

import os
import sys

from celery import Celery
from celery.signals import (
    after_setup_logger,
    after_setup_task_logger,
    task_postrun,
    task_prerun,
    worker_process_init,
    worker_process_shutdown,
    worker_ready,
    worker_shutdown,
)
from kombu import Queue
from task_bridge.mem_router import PRIORITY_STEPS, QueueName, TaskPriority

from src.bootstrap import get_settings
from src.common import get_logger, setup_logging
from src.common.context import clear_task_id, set_task_id
from src.config import JobsSettings
from src.interfaces import tasks as task_registry
from src.runtime import get_runtime

# Bare names are parsed by Celery's Click CLI and would silently override the
# configured URLs. Only CELERY_BROKER_URL / CELERY_RESULT_BACKEND are supported.
for _legacy_env in ("BROKER_URL", "RESULT_BACKEND", "CELERY_BROKER", "CELERY_BACKEND"):
    os.environ.pop(_legacy_env, None)

settings = get_settings()
setup_logging(settings)
logger = get_logger(__name__)

def _max_declared_time_limit(settings: JobsSettings) -> int:
    """The longest hard limit any task may run with.

    A per-registration override outlives the process-wide default, so the Redis
    visibility window has to cover the largest of the two: a task still running
    when its window expires can be delivered to a second worker, and a lowered
    ``JOBS_TASK_TIME_LIMIT`` must not shorten the window of a task that declares
    a longer budget of its own.
    """

    # Imported here rather than at module level: the registry builds task
    # registrations, and this module is imported by the adapter that renders
    # them.
    from src.interfaces.tasks.registry import get_jobs

    declared = [
        registration.time_limit
        for registration in get_jobs()
        if registration.time_limit is not None
    ]
    return max([settings.task_time_limit_seconds, *declared])


def _broker_transport_options(settings: JobsSettings) -> dict[str, object]:
    """Transport options the configured broker actually understands.

    ``visibility_timeout`` and ``priority_steps`` are Redis-transport knobs:
    AMQP redelivers on channel close instead of after a window, and it orders
    by the message's ``priority`` property rather than by bucket lists. Keeping
    them in the config on a RabbitMQ deployment would only mislead.
    """

    if not settings.resolved_celery_broker_url.startswith(("redis://", "rediss://")):
        return {}
    return {
        "visibility_timeout": _max_declared_time_limit(settings) + 600,
        "priority_steps": list(PRIORITY_STEPS),
    }


celery_app = Celery(
    "memory_jobs",
    broker=settings.resolved_celery_broker_url,
    backend=settings.resolved_celery_result_backend,
    include=["src.interfaces.tasks"],
)

celery_app.conf.update(
    # Serialization: JSON only, so every task argument is auditable.
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    # Observability
    task_track_started=True,
    task_ignore_result=False,
    worker_send_task_events=settings.worker_send_task_events,
    task_send_sent_event=settings.task_send_sent_event,
    # Limits. With acks_late a task killed by the hard limit is redelivered.
    task_time_limit=settings.task_time_limit_seconds,
    task_soft_time_limit=settings.task_soft_time_limit_seconds,
    # Delivery semantics
    task_acks_late=settings.task_acks_late,
    task_reject_on_worker_lost=settings.task_reject_on_worker_lost,
    worker_prefetch_multiplier=settings.worker_prefetch_multiplier,
    worker_disable_rate_limits=True,
    worker_redirect_stdouts_level="INFO",
    broker_connection_retry_on_startup=True,
    # Priority. On AMQP the level is the message's ``priority`` property, and
    # the queue must carry ``x-max-priority`` for RabbitMQ to order by it.
    # Only the queues this service owns get that argument: ``send_task`` to a
    # foreign queue (the API's memory/memory-rag/graphrag queues, which the
    # dispatch-admission worker publishes admitted work to) must declare it
    # exactly like its owner does, or RabbitMQ rejects one side with
    # PRECONDITION_FAILED. ``task_queue_max_priority`` would apply the argument
    # to *every* declared queue, so the owned queues are declared explicitly and
    # missing queues keep their owner's plain declaration.
    task_queues=(
        Queue(
            QueueName.MEMORY_JOBS.value,
            queue_arguments={"x-max-priority": settings.task_queue_max_priority},
        ),
        Queue(
            QueueName.MEMORY_FAST.value,
            queue_arguments={"x-max-priority": settings.task_queue_max_priority},
        ),
        Queue(
            QueueName.MEMORY_ADMISSION.value,
            queue_arguments={"x-max-priority": settings.task_queue_max_priority},
        ),
        Queue(
            QueueName.PROMPT_WORKBENCH.value,
            queue_arguments={"x-max-priority": settings.task_queue_max_priority},
        ),
        Queue(
            QueueName.MEMORY_PROJECTION.value,
            queue_arguments={"x-max-priority": settings.task_queue_max_priority},
        ),
        Queue(
            QueueName.MEMORY_SWEEP.value,
            queue_arguments={"x-max-priority": settings.task_queue_max_priority},
        ),
        # Declared here so every current memory-jobs dispatcher (including the
        # admission worker's ``send_task``) declares ``memory_graph_tasks`` with
        # the same ``x-max-priority`` even before a graph worker starts. Old-
        # version admission workers do not know this queue and would auto-declare
        # it without the argument: roll memory-jobs out before memory-profile.
        Queue(
            QueueName.MEMORY_GRAPH.value,
            queue_arguments={"x-max-priority": settings.task_queue_max_priority},
        ),
        Queue(
            QueueName.METADATA_MIGRATION.value,
            queue_arguments={"x-max-priority": settings.task_queue_max_priority},
        ),
    ),
    task_default_priority=int(TaskPriority.NORMAL),
    broker_transport_options=_broker_transport_options(settings),
    result_expires=settings.result_expires_seconds,
    # One backend instance for the whole process instead of one per thread.
    # With --pool=threads the default (thread-local) would build a Redis client
    # and connection pool for every worker thread.
    result_backend_thread_safe=settings.result_backend_thread_safe,
    # Queues and schedules are declared by task modules through the registry.
    task_default_queue=settings.task_default_queue,
    task_routes=dict(task_registry.TASK_ROUTES),
    beat_schedule=dict(task_registry.BEAT_SCHEDULE),
)

# Redis behind this deployment sits in front of a proxy that rejects HELLO,
# while redis-py 8 defaults to RESP3: Celery's own result-backend client would
# spend one failed handshake on every new connection. ``RedisManager`` pins
# RESP2 by hand; kombu's broker connections expose no equivalent knob.
_backend_connparams = getattr(celery_app.backend, "connparams", None)
if isinstance(_backend_connparams, dict):
    _backend_connparams.setdefault("protocol", 2)

# Imported for their side effect: registering tasks with this app. The registry
# import above already loads them, but keep the explicit call so a future switch
# to lazy autodiscovery does not change the boot behaviour.
celery_app.loader.import_default_modules()


@after_setup_logger.connect
@after_setup_task_logger.connect
def _configure_celery_logging(**_: object) -> None:
    """Keep a single structured handler after Celery installs its own."""

    setup_logging(settings, replace_existing=True)


@worker_process_init.connect
def _configure_worker_process(**_: object) -> None:
    """Give every forked child fresh clients before it serves a task."""

    # Never reuse sockets or pooled connections that were opened in the parent.
    get_runtime().reset_after_fork()


@worker_ready.connect
def _verify_startup_dependencies(**_: object) -> None:
    """Probe dependencies once per worker, whatever pool it runs.

    ``worker_process_init`` is only dispatched by fork-based pools, so the
    startup probe cannot live there: in ``--pool=threads`` deployments
    the worker itself is the only process and the probe would never
    run. ``worker_ready`` fires in the process that owns the worker; raising
    here aborts startup, which is the fail-fast this switch promises.
    """

    if not settings.startup_dependency_check:
        return
    try:
        health = get_runtime().verify_dependencies()
    except Exception:
        # ``Signal.send`` catches receiver exceptions and merely logs them, so
        # raising here would let an unhealthy worker boot and consume tasks.
        # ``SystemExit`` is a BaseException, so it escapes that handler.
        logger.error(
            "Worker dependencies unavailable, aborting startup",
            exc_info=True,
            extra={"event": "worker_dependencies_unavailable"},
        )
        sys.exit(1)
    logger.info(
        "Worker dependencies verified dependencies=%s",
        health,
        extra={"event": "worker_dependencies_verified"},
    )


@task_prerun.connect
def _bind_task_context(task_id: str | None = None, **_: object) -> None:
    set_task_id(task_id)


@task_postrun.connect
def _clear_task_context(**_: object) -> None:
    clear_task_id()


@worker_process_shutdown.connect
def _close_worker_process(**_: object) -> None:
    get_runtime().close()


@worker_shutdown.connect
def _close_worker(**_: object) -> None:
    get_runtime().close()
