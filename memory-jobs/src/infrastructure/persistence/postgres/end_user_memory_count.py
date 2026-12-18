"""Write the authoritative memory-node total back onto ``end_users.memory_count``.

The API does this at the end of ``write_message_task`` so the count a reader sees
matches Neo4j. The column drives the dashboard and the quota display, so a write
that never updates it leaves the number stale until something else recomputes it.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable

import sqlalchemy as sa
from sqlalchemy.orm import Session

from src.models import EndUser

logger = logging.getLogger(__name__)


class PostgresEndUserMemoryCount:
    """Store one end user's memory-node total."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def update(self, end_user_id: str, count: int) -> None:
        """Set ``memory_count``; a vanished user is not an error.

        The write already committed, so nothing here may raise: the caller treats
        a bookkeeping miss as logged noise, never as a failed memory.
        """

        if not end_user_id:
            return
        try:
            parsed = uuid.UUID(str(end_user_id))
        except (TypeError, ValueError):
            logger.warning("memory_count update skipped, invalid id: %r", end_user_id)
            return

        try:
            with self._session_factory() as session:
                session.execute(
                    sa.update(EndUser)
                    # API parity: ``update_memory_count`` only touches active
                    # users; a merged/deactivated row keeps its old count.
                    .where(EndUser.id == parsed, EndUser.is_active.is_(True))
                    .values(memory_count=max(0, int(count)))
                )
                session.commit()
        except Exception:  # noqa: BLE001 - post-commit bookkeeping must not raise
            logger.warning(
                "memory_count update failed: end_user=%s", end_user_id, exc_info=True
            )


__all__ = ["PostgresEndUserMemoryCount"]
