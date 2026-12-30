"""Script-only mappings for legacy model-key migration and rollback tools.


Runtime application code does not import this module. The legacy tables remain
host-managed until they are retired and dropped.
"""
from __future__ import annotations

import uuid

from sqlalchemy import Boolean, Column, DateTime, JSON, String, Table, text
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import DeclarativeBase

from app.core.utils.datetime_utils import utcnow_naive



class LegacyBase(DeclarativeBase):
    pass


class LegacyBaseModel(LegacyBase):
    __abstract__ = True

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    created_at = Column(DateTime, default=utcnow_naive)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive)
    is_active = Column(Boolean, nullable=False, default=True)



class ModelApiKey(LegacyBaseModel):
    __tablename__ = "model_api_keys"

    model_name = Column(String, nullable=False)
    description = Column(String)
    provider = Column(String, nullable=False)
    api_key = Column(String, nullable=False)
    api_base = Column(String)
    capability = Column(
        ARRAY(String),
        nullable=False,
        default=list,
        server_default=text("'{}'::varchar[]"),
    )
    is_omni = Column(Boolean, nullable=False, default=False, server_default="false")
    config = Column(JSON)
    usage_count = Column(String, default="0")
    last_used_at = Column(DateTime)
    priority = Column(String, default="1")


model_config_api_key_association = Table(
    "model_config_api_key_association",
    LegacyBase.metadata,
    Column("model_config_id", UUID(as_uuid=True), primary_key=True),
    Column("api_key_id", UUID(as_uuid=True), primary_key=True),
    Column("created_at", DateTime, default=utcnow_naive),
)
