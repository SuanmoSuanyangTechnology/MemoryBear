"""Host-owned forgetting audit and cycle history tables.

Reference mappings of ``memory_forget_model.py`` and
``forgetting_cycle_history_model.py``; the DDL stays with the API.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import Boolean, Column, DateTime, Float, Index, Integer, String
from sqlalchemy.dialects.postgresql import UUID

from src.models.base import Base


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class ForgetAudit(Base):
    __tablename__ = "memory_forget_log"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    end_user_id = Column(UUID(as_uuid=True), nullable=False)
    node_id = Column(String, nullable=False)
    node_type = Column(String, nullable=False)
    content = Column(String, nullable=False)
    trigger = Column(Integer, nullable=False)
    reason = Column(String, nullable=False)
    recoverable = Column(Boolean, nullable=False)
    operator = Column(UUID(as_uuid=True), nullable=True)
    delete_at = Column(DateTime, nullable=False)
    is_recovered = Column(Boolean, nullable=False, default=False)


class ForgetHistory(Base):
    __tablename__ = "forgetting_cycle_history"
    __table_args__ = (
        Index("idx_end_user_time", "end_user_id", "execution_time"),
        Index("idx_execution_time", "execution_time"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    end_user_id = Column(String(255), nullable=False)
    execution_time = Column(DateTime, nullable=False, default=_utcnow_naive)
    merged_count = Column(Integer, default=0)
    failed_count = Column(Integer, default=0)
    average_activation_value = Column(Float, nullable=True)
    total_nodes = Column(Integer, default=0)
    low_activation_nodes = Column(Integer, default=0)
    duration_seconds = Column(Float, nullable=True)
    trigger_type = Column(String(50), default="manual")


__all__ = ["ForgetAudit", "ForgetHistory"]
