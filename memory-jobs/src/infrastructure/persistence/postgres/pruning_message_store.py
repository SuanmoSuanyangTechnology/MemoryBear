"""PostgreSQL access for ``memory_messages.pruned_content``.

Mirrors the API's ``MemoryMessageRepository.batch_get_pruned_content`` and
``batch_update_pruned_content`` (single CASE UPDATE for the whole batch).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from src.models import MemoryMessage

logger = logging.getLogger(__name__)


class PostgresPruningMessageStore:
    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def batch_update_pruned_content(
        self,
        *,
        updates: list[tuple[int, str, str | None]],
        conversation_id: str,
        end_user_id: str,
        source: str,
    ) -> None:
        if not updates:
            return
        seqs = [u[0] for u in updates]
        content_whens = {u[0]: u[1] for u in updates}
        content_case = sa.case(content_whens, value=MemoryMessage.message_seq)
        hint_whens = {
            u[0]: u[2] for u in updates if len(u) > 2 and u[2] is not None
        }
        if conversation_id:
            conv_uuid = uuid.UUID(conversation_id)
            where_clause = sa.and_(
                MemoryMessage.conversation_id == conv_uuid,
                MemoryMessage.message_seq.in_(seqs),
            )
        else:
            where_clause = sa.and_(
                MemoryMessage.end_user_id == end_user_id,
                MemoryMessage.source == source,
                MemoryMessage.conversation_id.is_(None),
                MemoryMessage.message_seq.in_(seqs),
            )
        values: dict[str, Any] = {"pruned_content": content_case}
        if hint_whens:
            values["topic_entity_hint"] = sa.case(
                hint_whens, value=MemoryMessage.message_seq
            )
        with self._session_factory() as session:
            session.execute(
                sa.update(MemoryMessage).where(where_clause).values(**values)
            )
            session.commit()

    def batch_get_pruned_content(
        self,
        *,
        seqs: list[int],
        conversation_id: str,
        end_user_id: str,
        source: str,
    ) -> dict[int, dict[str, Any]]:
        if not seqs:
            return {}
        if conversation_id:
            conv_uuid = uuid.UUID(conversation_id)
            where_clause = sa.and_(
                MemoryMessage.conversation_id == conv_uuid,
                MemoryMessage.message_seq.in_(seqs),
                MemoryMessage.pruned_content.isnot(None),
            )
        else:
            where_clause = sa.and_(
                MemoryMessage.end_user_id == end_user_id,
                MemoryMessage.source == source,
                MemoryMessage.conversation_id.is_(None),
                MemoryMessage.message_seq.in_(seqs),
                MemoryMessage.pruned_content.isnot(None),
            )
        with self._session_factory() as session:
            rows = session.execute(
                sa.select(
                    MemoryMessage.message_seq,
                    MemoryMessage.pruned_content,
                    MemoryMessage.topic_entity_hint,
                ).where(where_clause)
            ).all()
        return {
            row.message_seq: {
                "pruned_content": row.pruned_content,
                "topic_entity_hint": row.topic_entity_hint,
            }
            for row in rows
        }


__all__ = ["PostgresPruningMessageStore"]