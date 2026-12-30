"""Isolate failed document or original-file writes within a batch transaction."""

import logging
from collections.abc import Callable
from uuid import UUID

from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


def write_groups(
    db: Session, groups: list[UUID], write: Callable[[list[UUID]], None],
) -> set[UUID]:
    """Write once on the normal path. Split only failed savepoints to isolate bad rows."""
    if not groups:
        return set()
    try:
        with db.begin_nested():
            write(groups)
        return set()
    except (DataError, IntegrityError) as exc:
        if exc.connection_invalidated or not db.is_active:
            raise
        if len(groups) == 1:
            logger.warning("Document batch write failed group_id=%s error=%s",
                           groups[0], type(exc).__name__)
            return {groups[0]}
    middle = len(groups) // 2
    return write_groups(db, groups[:middle], write) | write_groups(db, groups[middle:], write)
