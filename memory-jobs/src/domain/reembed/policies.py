"""Status vocabulary and retry/terminal rules of the re-embed state machine.

Ported verbatim from the API's ``memory_reembed_job_model`` /
``memory_reembed_service`` so the two services agree on every lifecycle
decision while both may still touch the same job rows.
"""

from __future__ import annotations

from enum import StrEnum


class ReembedJobStatus(StrEnum):
    pending = "pending"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"


class ReembedUserStatus(StrEnum):
    pending = "pending"
    running = "running"
    done = "done"
    failed = "failed"


ACTIVE_JOB_STATUSES: tuple[str, ...] = (
    ReembedJobStatus.pending.value,
    ReembedJobStatus.running.value,
)
TERMINAL_JOB_STATUSES: tuple[str, ...] = (
    ReembedJobStatus.succeeded.value,
    ReembedJobStatus.failed.value,
)

#: Attempts per end_user, including the first one. Once spent, a failed row
#: is terminal and only a manual retry can requeue it.
REEMBED_MAX_ATTEMPTS = 3
#: A ``running`` row not renewed for this long belongs to a dead worker.
REEMBED_STALE_RUNNING_SECONDS = 15 * 60
#: A ``pending`` job younger than this may just be waiting for a slow broker.
REEMBED_PENDING_REDISPATCH_SECONDS = 5 * 60

# ── notification reason codes (shared with the API's alert contract) ───────
UNSUPPORTED_EMBEDDING_DIMENSION = "UNSUPPORTED_EMBEDDING_DIMENSION"
EMBEDDING_PROBE_FAILED = "EMBEDDING_PROBE_FAILED"
END_USER_REBUILD_FAILED = "END_USER_REBUILD_FAILED"
WORKER_CRASHED = "WORKER_CRASHED"

REEMBED_FAILURE_REASONS = frozenset(
    {
        UNSUPPORTED_EMBEDDING_DIMENSION,
        EMBEDDING_PROBE_FAILED,
        END_USER_REBUILD_FAILED,
        WORKER_CRASHED,
    }
)


def is_user_terminal(
    status: str,
    attempts: int,
    *,
    stale_running: bool = False,
) -> bool:
    """Whether no further work will be attempted for one end_user row.

    The single policy shared by the driver's claim filter and the job
    finalizer, exactly as in the API implementation.
    """

    if status == ReembedUserStatus.done.value:
        return True
    if status == ReembedUserStatus.failed.value:
        return attempts >= REEMBED_MAX_ATTEMPTS
    if status == ReembedUserStatus.running.value:
        return stale_running and attempts >= REEMBED_MAX_ATTEMPTS
    return False


__all__ = [
    "ACTIVE_JOB_STATUSES",
    "EMBEDDING_PROBE_FAILED",
    "END_USER_REBUILD_FAILED",
    "REEMBED_FAILURE_REASONS",
    "REEMBED_MAX_ATTEMPTS",
    "REEMBED_PENDING_REDISPATCH_SECONDS",
    "REEMBED_STALE_RUNNING_SECONDS",
    "TERMINAL_JOB_STATUSES",
    "UNSUPPORTED_EMBEDDING_DIMENSION",
    "WORKER_CRASHED",
    "ReembedJobStatus",
    "ReembedUserStatus",
    "is_user_terminal",
]
