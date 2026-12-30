"""Host-owned saved emotion suggestions table.

Reference mapping of ``api/app/models/implicit_emotions_storage_model.py``; the
DDL stays with the API. Only the columns this service reads/writes are modeled.

The ``end_user_id`` UNIQUE constraint is host-owned and required: the upsert
uses it as the conflict target. memory-jobs never creates this table.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, Index, String
from sqlalchemy.dialects.postgresql import JSONB, UUID

from src.models.base import Base


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class EmotionStorage(Base):
    __tablename__ = "implicit_emotions_storage"
    __table_args__ = (Index("idx_updated_at", "updated_at"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    end_user_id = Column(String(255), nullable=False, unique=True)
    implicit_profile = Column(JSONB, nullable=True)
    emotion_suggestions = Column(JSONB, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_utcnow_naive)
    updated_at = Column(
        DateTime, nullable=False, default=_utcnow_naive, onupdate=_utcnow_naive
    )
    implicit_generated_at = Column(DateTime, nullable=True)
    emotion_generated_at = Column(DateTime, nullable=True)


__all__ = ["EmotionStorage"]
