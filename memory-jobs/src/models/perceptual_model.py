"""Reference mappings for API-owned file / perceptual memory tables."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, Integer, String
from sqlalchemy.dialects.postgresql import JSONB, UUID

from src.models.base import Base


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class MemoryPerceptualModel(Base):
    __tablename__ = "memory_perceptual"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    end_user_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    perceptual_type = Column(Integer, index=True, nullable=False)
    storage_service = Column(Integer, default=0)
    file_path = Column(String, nullable=False)
    file_name = Column(String, nullable=False)
    file_ext = Column(String, nullable=False)
    summary = Column(String, nullable=True)
    meta_data = Column(JSONB, nullable=True)
    created_time = Column(DateTime, default=_utcnow_naive)


__all__ = ["MemoryPerceptualModel"]
