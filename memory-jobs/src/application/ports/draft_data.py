"""Persistence, graph and lock ports for draft end-user cleanup."""

from __future__ import annotations

from typing import Protocol
from uuid import UUID


class DraftDataRepository(Protocol):
    def candidate_page(self, after: UUID | None, limit: int) -> list[UUID]:
        """One keyset page of active draft end users, ordered by id.

        A draft end user is an active ``end_users`` row whose ``other_id``
        matches a ``users.id``. ``after`` is the previous page's last id.
        """
        ...

    def deactivate_candidate(self, end_user_id: UUID) -> bool:
        """Deactivate the user only if it is still an active draft end user.

        The active and ``users`` predicates are part of the UPDATE itself, so
        a concurrent cleanup or unlink cannot be overwritten by a stale check.
        Returns whether a row was updated.
        """
        ...


class DraftDataGraphCleaner(Protocol):
    def delete_end_user_nodes(self, end_user_id: str) -> int:
        """Delete every node owned by the end user and enqueue DELETE events.

        Returns the number of deleted nodes. Raises when Neo4j validation,
        remaining-node verification or outbox enqueue fails; the caller treats
        graph cleanup as best effort after the PostgreSQL deactivation.
        """
        ...


class DraftDataWriteLock(Protocol):
    def acquire(self) -> bool: ...

    def ensure_valid(self) -> None: ...

    def release(self) -> None: ...


class DraftDataCoordination(Protocol):
    def write_lock(self, end_user_id: str) -> DraftDataWriteLock:
        """The fail-closed ``memory_write:{end_user_id}`` fair lock."""
        ...
