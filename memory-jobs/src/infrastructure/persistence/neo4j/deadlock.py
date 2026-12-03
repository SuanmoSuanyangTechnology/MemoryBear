"""Neo4j deadlock detection for the fast-write writer.

The fast path runs one managed write transaction per unit and retries a lock
cycle three times with a linear backoff, like the API's ``_persist`` loop.
"""

from __future__ import annotations

#: The API retries a deadlocked write three times with a linear backoff.
MAX_COMMIT_ATTEMPTS = 3
DEADLOCK_BACKOFF_SECONDS = 1.0


def is_deadlock(error: BaseException) -> bool:
    """Whether Neo4j rejected the transaction because of a lock cycle."""

    code = getattr(error, "code", None)
    if isinstance(code, str) and "DeadlockDetected" in code:
        return True
    try:
        return "deadlock" in str(error).lower()
    except Exception:  # noqa: BLE001 - never mask the original write failure
        return False


__all__ = ["DEADLOCK_BACKOFF_SECONDS", "MAX_COMMIT_ATTEMPTS", "is_deadlock"]
