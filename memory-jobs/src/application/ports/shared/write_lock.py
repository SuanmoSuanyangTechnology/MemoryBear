"""Ports of the ``memory_write:{user}`` lock protocol (A2 S5e).

Deletion and identity-merge mutate ownership under this lock; a write that does not
take it can resurrect a deleted owner or leave data on a merged-away id, which the
read paths then never find. The API implements the protocol as
resolve -> lock -> re-resolve; these ports keep the pieces injectable so the
algorithm is testable without Redis or PostgreSQL.
"""

from __future__ import annotations

from typing import Protocol


class OwnerGone(RuntimeError):
    """The end user was deleted: the write must be abandoned."""


class WriteLockTimeout(RuntimeError):
    """Deletion/merge holds the lock; the task should be retried."""


class OwnerResolver(Protocol):
    """Resolve the current owner and whether it is still active."""

    def resolve_owner(self, end_user_id: str) -> tuple[str, bool]: ...


class WriteLock(Protocol):
    def acquire(self) -> bool: ...

    def release(self) -> None: ...


class WriteLockFactory(Protocol):
    def __call__(self, owner_id: str) -> WriteLock: ...


__all__ = [
    "OwnerGone",
    "OwnerResolver",
    "WriteLock",
    "WriteLockFactory",
    "WriteLockTimeout",
]