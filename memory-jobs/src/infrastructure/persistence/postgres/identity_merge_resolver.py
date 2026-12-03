"""Resolve the write target after a possible end-user merge.

Mirrors the API's ``resolve_merge_by_origin_id``: take the newest merge row for
the origin id (``id DESC``) and only redirect when the target is still active.
A malformed id is a deterministic failure — the task must abort rather than write
under an id no read path can resolve.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

import sqlalchemy as sa
from sqlalchemy.orm import Session

from src.models import EndUser, EndUserMerge


class PostgresIdentityMergeResolver:
    """Read the merge table and the target user's active flag."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def resolve(self, origin_id: uuid.UUID) -> uuid.UUID | None:
        with self._session_factory() as session:
            target_id = session.execute(
                sa.select(EndUserMerge.target_id)
                .where(EndUserMerge.origin_id == origin_id)
                .order_by(EndUserMerge.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if target_id is None:
                return None
            active = session.execute(
                sa.select(EndUser.id)
                .where(
                    EndUser.id == target_id,
                    EndUser.is_active.is_(True),
                )
                .limit(1)
            ).scalar_one_or_none()
            return target_id if active is not None else None


__all__ = ["PostgresIdentityMergeResolver"]
