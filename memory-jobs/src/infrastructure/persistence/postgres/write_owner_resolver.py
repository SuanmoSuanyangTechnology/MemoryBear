"""Resolve a queued write's active owner against PostgreSQL.

Mirrors the API's ``EndUserRepository.get_end_user_by_id`` at write time:

* an active row with the origin id wins;
* otherwise the newest ``end_user_merge`` row's target wins when still active;
* otherwise the owner is gone (deleted) and the RAG write is abandoned.

This is deliberately stricter than the producer-side merge resolver: returning
``None`` for "no merge row" would write under the origin id even when the origin
was deleted, resurrecting a user no read path can see.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

import sqlalchemy as sa
from sqlalchemy.orm import Session

from src.models import EndUser, EndUserMerge


class PostgresWriteOwnerResolver:
    """Read the end-user row and the merge table for one origin id."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def resolve_active(self, origin_id: uuid.UUID) -> uuid.UUID | None:
        with self._session_factory() as session:
            active = session.execute(
                sa.select(EndUser.id)
                .where(
                    EndUser.id == origin_id,
                    EndUser.is_active.is_(True),
                )
                .limit(1)
            ).scalar_one_or_none()
            if active is not None:
                return active

            target_id = session.execute(
                sa.select(EndUserMerge.target_id)
                .where(EndUserMerge.origin_id == origin_id)
                .order_by(EndUserMerge.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if target_id is None:
                return None

            target_active = session.execute(
                sa.select(EndUser.id)
                .where(
                    EndUser.id == target_id,
                    EndUser.is_active.is_(True),
                )
                .limit(1)
            ).scalar_one_or_none()
            return target_active


__all__ = ["PostgresWriteOwnerResolver"]