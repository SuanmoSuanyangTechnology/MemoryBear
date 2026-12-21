"""Publish re-embed tasks to memory-jobs.

The re-embed state machine and its workers now live in ``memory-jobs``
(``memory_jobs.reembed.*``). The profile keeps the HTTP/control plane: it
creates the job row or reopens a failed one, then publishes the driver or a
per-user unit through the shared ``task_bridge.mem_router`` contract.

A publish failure is logged, not raised: the durable state was already
committed, and the periodic reconciler (``memory_jobs.reembed.scan``) will
re-dispatch jobs/units that are still active or pending.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Protocol
from uuid import UUID

from task_bridge.mem_router import QueueName, TaskName, TaskPriority

logger = logging.getLogger(__name__)


class _TaskSubmitter(Protocol):
    async def submit(
        self,
        task_name: str,
        *,
        kwargs: Mapping[str, Any],
        queue: str = QueueName.MEMORY_JOBS.value,
        priority: int | None = TaskPriority.INTERACTIVE,
    ) -> str: ...


async def dispatch_reembed_job(
    publisher: _TaskSubmitter,
    *,
    job_id: UUID | str,
) -> str | None:
    """Enqueue the re-embed driver after a job was created or reopened."""

    try:
        return await publisher.submit(
            TaskName.REEMBED_RUN_JOB.value,
            kwargs={"job_id": str(job_id)},
            queue=QueueName.MEMORY_JOBS.value,
            priority=int(TaskPriority.NORMAL),
        )
    except (AttributeError, TypeError):
        # Programming errors (missing/wrong publisher, non-awaitable submit)
        # must surface instead of being treated as a broker outage.
        raise
    except Exception as exc:  # noqa: BLE001 - reconciler owns the retry
        logger.error(
            "memory re-embed job dispatch failed: job=%s error=%s",
            job_id,
            exc,
            exc_info=True,
        )
        return None


async def dispatch_reembed_end_user(
    publisher: _TaskSubmitter,
    *,
    job_id: UUID | str,
    end_user_id: str,
) -> str | None:
    """Enqueue one end_user's rebuild after its row was reset to ``pending``."""

    try:
        return await publisher.submit(
            TaskName.REEMBED_END_USER.value,
            kwargs={"job_id": str(job_id), "end_user_id": end_user_id},
            queue=QueueName.MEMORY_JOBS.value,
            priority=int(TaskPriority.NORMAL),
        )
    except (AttributeError, TypeError):
        # Same as dispatch_reembed_job: wiring bugs must not look like a broker
        # outage and disappear behind the reconciler fallback.
        raise
    except Exception as exc:  # noqa: BLE001 - reconciler owns the retry
        logger.error(
            "memory re-embed end_user dispatch failed: job=%s end_user=%s error=%s",
            job_id,
            end_user_id,
            exc,
            exc_info=True,
        )
        return None


__all__ = [
    "dispatch_reembed_end_user",
    "dispatch_reembed_job",
]
