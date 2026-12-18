"""Advance ``end_users.write_time`` after a committed memory write.

The reflection batch picks active users by this column, so a write that never
touches it (API, MCP and this worker alike) would leave the user invisible to
reflection. The API updates it at the end of ``write_message_task``; this adapter
is the same update, reading and writing one row.

A missing user is not an error — the row may have been deleted while the unit was
queued — and a failed update must not fail a write that already committed.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from src.models import EndUser

logger = logging.getLogger(__name__)


def _utcnow_naive() -> datetime:
    """The column is timezone-naive UTC; the API writes it the same way."""

    return datetime.now(UTC).replace(tzinfo=None)


class PostgresEndUserWriteTime:
    """Bump one end user's last-write timestamp."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def touch(self, end_user_id: str) -> None:
        """Set ``write_time`` to now for ``end_user_id``."""

        if not end_user_id:
            return
        try:
            parsed = uuid.UUID(str(end_user_id))
        except (TypeError, ValueError):
            logger.warning("write_time update skipped, invalid id: %r", end_user_id)
            return

        try:
            with self._session_factory() as session:
                result = session.execute(
                    sa.update(EndUser)
                    .where(EndUser.id == parsed)
                    .values(write_time=_utcnow_naive())
                )
                session.commit()
        except Exception:  # noqa: BLE001 - a post-commit hook must not fail the write
            logger.warning(
                "write_time update failed: end_user=%s", end_user_id, exc_info=True
            )
            return

        if not getattr(result, "rowcount", 1):
            logger.warning("write_time update found no end user: %s", end_user_id)


__all__ = ["PostgresEndUserWriteTime"]
