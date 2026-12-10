"""Existing API-owned display table; fast write appends activity rows.

Reference mapping only: the DDL, the unique constraint and the partial RETRIEVE
index live with the API's migration chain. Fast write relies on the unique
``(end_user_id, operation_id, operation, memory_id)`` constraint for its
idempotent ``ON CONFLICT DO NOTHING`` insert.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    Column,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID

from src.models.base import Base


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class MemoryDisplayRecord(Base):
    __tablename__ = "memory_display_records"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    end_user_id = Column(UUID(as_uuid=True), nullable=False)
    workspace_id = Column(UUID(as_uuid=True), nullable=True)
    operation_id = Column(UUID(as_uuid=True), nullable=False)
    operation = Column(String(16), nullable=False)
    memory_id = Column(String(255), nullable=True)
    memory_type = Column(String(32), nullable=True)
    name = Column(String(255), nullable=True)
    content = Column(Text, nullable=False)
    score = Column(Float, nullable=True)
    rank = Column(Integer, nullable=True)
    search_mode = Column(String(16), nullable=True)
    query = Column(Text, nullable=True)
    occurred_at = Column(DateTime, nullable=False, default=_utcnow_naive)

    __table_args__ = (
        UniqueConstraint(
            "end_user_id",
            "operation_id",
            "operation",
            "memory_id",
            name="uq_memory_display_records_user_op_memory",
        ),
        # PostgreSQL allows multiple NULLs in a unique constraint; retrieve
        # rows (memory_id IS NULL) are deduplicated by this partial index.
        Index(
            "uq_memory_display_retrieve_user_operation",
            "end_user_id",
            "operation_id",
            unique=True,
            postgresql_where=text("operation = 'RETRIEVE'"),
        ),
        Index(
            "idx_memory_display_retrieve_user_occurred",
            "end_user_id",
            occurred_at.desc(),
            id.desc(),
            postgresql_where=text("operation = 'RETRIEVE'"),
        ),
        Index(
            "idx_memory_display_write_user_occurred",
            "end_user_id",
            occurred_at.desc(),
            id.desc(),
            postgresql_where=text("operation = 'WRITE'"),
        ),
        Index(
            "idx_memory_display_write_ws_occurred",
            "workspace_id",
            occurred_at.desc(),
            id.desc(),
            postgresql_where=text("operation = 'WRITE'"),
        ),
        Index(
            "idx_memory_display_retrieve_ws_occurred",
            "workspace_id",
            occurred_at.desc(),
            id.desc(),
            postgresql_where=text("operation = 'RETRIEVE'"),
        ),
    )


__all__ = ["MemoryDisplayRecord"]
