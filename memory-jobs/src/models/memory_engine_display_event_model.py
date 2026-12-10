"""Existing API-owned engine display table; GDS only inserts value events.

Reference mapping of ``api/app/models/memory_engine_display_event_model.py``; the
DDL and constraints stay with the API.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID

from src.models.base import Base


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class MemoryEngineDisplayEvent(Base):
    __tablename__ = "memory_engine_display_records"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    end_user_id = Column(UUID(as_uuid=True), nullable=False)
    workspace_id = Column(UUID(as_uuid=True), nullable=True)
    operation_id = Column(UUID(as_uuid=True), nullable=False)
    engine_type = Column(String(32), nullable=False)
    details = Column(JSONB, nullable=False, server_default="{}")
    occurred_at = Column(DateTime, nullable=False, default=_utcnow_naive)

    __table_args__ = (
        UniqueConstraint(
            "end_user_id", "engine_type", "operation_id", name="uq_engine_display_user_type_op"
        ),
        Index("idx_engine_display_ws_occurred", "workspace_id", occurred_at.desc()),
    )


__all__ = ["MemoryEngineDisplayEvent"]
