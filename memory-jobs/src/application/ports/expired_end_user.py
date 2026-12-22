"""Persistence and Redis coordination ports for expired temporary end users."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol
from uuid import UUID

from src.application.ports.shared.reservation import Reservation


class ExpiredEndUserRepository(Protocol):
    def expired_temporary_page(
        self,
        now: datetime,
        after: tuple[datetime, UUID] | None,
        limit: int,
    ) -> list[tuple[UUID, datetime]]:
        """One keyset page of expired users as ``(end_user_id, write_time)``.

        Ordered by ``(write_time, end_user_id)``; ``after`` is the previous
        page's last ``(write_time, end_user_id)``. A user is expired when it is
        active, temporary, past its workspace's ``retention_days``, and its
        grace period is unset or elapsed.
        """
        ...

    def soft_delete_expired(self, end_user_id: UUID, now: datetime) -> bool:
        """Soft-delete only if the user is still an expired temporary identity.

        The expiry, identity and active predicates are part of the UPDATE
        itself, so a concurrent confirmation, renewal or deletion can never be
        overwritten by a stale check. Returns whether a row was updated.
        """
        ...


class ExpiredEndUserWriteLock(Protocol):
    def acquire(self) -> bool: ...

    def ensure_valid(self) -> None: ...

    def release(self) -> None: ...


class ExpiredEndUserCoordination(Reservation, Protocol):
    """Per-user inflight reservations plus the fail-closed memory write lock."""

    def write_lock(self, end_user_id: str) -> ExpiredEndUserWriteLock: ...
