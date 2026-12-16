"""Existing API-owned engine display table; GDS only inserts value events."""

from sqlalchemy import Column, DateTime, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID

from src.models.base import Base


class MemoryEngineDisplayEvent(Base):
    __tablename__ = "memory_engine_display_records"

    id = Column(UUID(as_uuid=True), primary_key=True)
    end_user_id = Column(UUID(as_uuid=True), nullable=False)
    workspace_id = Column(UUID(as_uuid=True), nullable=True)
    operation_id = Column(UUID(as_uuid=True), nullable=False)
    engine_type = Column(String(32), nullable=False)
    details = Column(JSONB, nullable=False)
    occurred_at = Column(DateTime, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "end_user_id", "engine_type", "operation_id", name="uq_engine_display_user_type_op"
        ),
    )
