"""Ports for per-user reservations and exclusive write locks.

The token identifies *one attempt*, not one execution: a retried attempt that
reuses its token re-enters the lock it already holds, while any other token is
refused for as long as the key lives. The port knows nothing about the transport
that produced the token.
"""

from __future__ import annotations

from typing import Protocol


class WriteLock(Protocol):
    def acquire(self) -> bool: ...

    def release(self) -> None: ...

    def is_valid(self) -> bool:
        """Whether the lock is still held.

        A fair lock with auto-renewal can lose its lease while the caller works;
        a critical section that must exclude delete/merge has to re-check this
        before committing its write.
        """
        ...


class InflightLock(Protocol):
    def acquire(self, end_user_id: str, token: str) -> bool: ...

    def release(self, end_user_id: str, token: str) -> None: ...

    def is_locked(self, end_user_id: str) -> bool: ...


class MetadataMigrationLock(InflightLock, Protocol):
    """Unlike cache refresh, migration fails closed on lost ownership."""

    def ensure_valid(self) -> None: ...


class MetadataMigrationCircuitBreaker(Protocol):
    """Workspace-level pause for repeated model configuration failures."""

    def is_open(self, workspace_id: str) -> bool: ...

    def open(self, workspace_id: str) -> None: ...
