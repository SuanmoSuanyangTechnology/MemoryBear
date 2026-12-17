"""Reference mapping of the API-owned ``memory_messages`` table.

The API owns the DDL and the producer; memory-jobs reads the table for the flush
sweep and the fast-write scene context. This is a reference mapping only (no
Alembic, no ``create_all``), mirroring ``api/app/models/memory_message_model.py``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSON, UUID

from src.models.base import Base


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class MemoryMessage(Base):
    __tablename__ = "memory_messages"
    __table_args__ = (
        Index("idx_memory_messages_conv_seq", "conversation_id", "message_seq"),
        Index("idx_memory_messages_user_source", "end_user_id", "source"),
        Index(
            "idx_memory_messages_scene_shifted_conversation",
            "end_user_id",
            "conversation_id",
            "created_at",
            "id",
            postgresql_where=text(
                "conversation_id IS NOT NULL AND role = 'user' "
                "AND should_memorize = TRUE AND scene_boundary = 'SHIFTED'"
            ),
        ),
        Index(
            "idx_memory_messages_scene_shifted_source",
            "end_user_id",
            "source",
            "created_at",
            "id",
            postgresql_where=text(
                "conversation_id IS NULL AND role = 'user' "
                "AND should_memorize = TRUE AND scene_boundary = 'SHIFTED'"
            ),
        ),
        Index(
            "idx_memory_messages_scene_conversation_order",
            "end_user_id",
            "conversation_id",
            "created_at",
            "message_seq",
            "id",
            postgresql_where=text(
                "conversation_id IS NOT NULL AND should_memorize = TRUE "
                "AND role IN ('user', 'assistant')"
            ),
        ),
        Index(
            "idx_memory_messages_scene_source_order",
            "end_user_id",
            "source",
            "created_at",
            "message_seq",
            "id",
            postgresql_where=text(
                "conversation_id IS NULL AND should_memorize = TRUE "
                "AND role IN ('user', 'assistant')"
            ),
        ),
        Index(
            "idx_memory_messages_scene_unclaimed_scan",
            "created_at",
            "id",
            postgresql_where=text(
                "role = 'user' AND should_memorize = TRUE "
                "AND scene_boundary = 'SHIFTED' "
                "AND scene_summary_claimed_at IS NULL"
            ),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    conversation_id = Column(
        UUID(as_uuid=True),
        ForeignKey("conversations.id"),
        nullable=True,
    )
    original_message_id = Column(UUID(as_uuid=True), nullable=True)
    end_user_id = Column(String, nullable=False)
    source = Column(String(32), nullable=False, default="agent")
    role = Column(String(20), nullable=False)
    content = Column(Text, nullable=False)
    message_seq = Column(Integer, nullable=False)
    should_memorize = Column(Boolean, nullable=False, default=True)
    files = Column(JSON, nullable=True)
    dialog_at = Column(String(64), nullable=True)
    pruned_content = Column(Text, nullable=True)
    topic_entity_hint = Column(String(512), nullable=True)
    scene_boundary = Column(String(32), nullable=True)
    scene_summary_claimed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=_utcnow_naive)


__all__ = ["MemoryMessage"]
