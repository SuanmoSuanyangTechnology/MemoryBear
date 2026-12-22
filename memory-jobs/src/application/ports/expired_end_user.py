"""Persistence and Redis coordination ports for expired temporary end users."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol
from uuid import UUID

from src.application.ports.shared.lock import WriteLock
from src.application.ports.shared.reservation import Reservation


class ExpiredEndUserRepository(Protocol):
    def expired_temporary_ids(self, now: datetime) -> list[UUID]:
        """Active temporary users past their workspace retention and grace period."""
        ...

    def is_expired_temporary(self, end_user_id: UUID, now: datetime) -> bool:
        """Re-check one user immediately before soft deletion."""
        ...

    def soft_delete(self, end_user_id: UUID) -> bool:
        """Set ``is_active`` to false for an active user; false when none matched."""
        ...


class ExpiredEndUserCoordination(Reservation, Protocol):
    """Per-user inflight reservations plus the fail-closed memory write lock."""

    def write_lock(self, end_user_id: str) -> WriteLock: ...
