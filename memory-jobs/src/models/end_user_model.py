"""Host-owned end-user tables."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID

from src.models.base import Base

#: Host-owned ``end_users.identity_status`` value for temporary identities.
IDENTITY_STATUS_TEMPORARY = "temporary"


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class EndUser(Base):
    __tablename__ = "end_users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id = Column(UUID(as_uuid=True), nullable=False)
    other_id = Column(String, nullable=True)
    other_name = Column(String, nullable=False, default="")
    is_active = Column(Boolean, nullable=False, default=True)
    identity_status = Column(
        String,
        nullable=False,
        default=IDENTITY_STATUS_TEMPORARY,
        server_default=IDENTITY_STATUS_TEMPORARY,
        comment="身份状态: temporary / confirmed / expired",
    )
    memory_count = Column(Integer, nullable=False, default=0)
    memory_tags = Column(JSONB, nullable=True)
    memory_tags_source_fingerprint = Column(String, nullable=True)
    memory_tags_updated_at = Column(DateTime, nullable=True)
    write_time = Column(DateTime, nullable=True)
    grace_period_until = Column(
        DateTime,
        nullable=True,
        comment="宽限期截止时间，NULL 表示未触发宽限期",
    )
    created_at = Column(DateTime, nullable=True, default=_utcnow_naive)
    memory_insight = Column(Text, nullable=True)
    behavior_pattern = Column(Text, nullable=True)
    key_findings = Column(Text, nullable=True)
    growth_trajectory = Column(Text, nullable=True)
    memory_insight_updated_at = Column(DateTime, nullable=True)
    rag_tags = Column(Text, nullable=True)
    rag_personas = Column(Text, nullable=True)
    user_summary = Column(Text, nullable=True)
    personality_traits = Column(Text, nullable=True)
    core_values = Column(Text, nullable=True)
    one_sentence_summary = Column(Text, nullable=True)
    user_summary_updated_at = Column(DateTime, nullable=True)


class EndUserMerge(Base):
    __tablename__ = "end_user_merge"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id = Column(UUID(as_uuid=True), nullable=False)
    origin_id = Column(UUID(as_uuid=True), nullable=True)
    target_id = Column(UUID(as_uuid=True), nullable=False)
