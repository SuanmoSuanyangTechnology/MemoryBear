"""Workspace memory totals stored in the API-owned history table."""

from sqlalchemy import Column, DateTime, Integer
from sqlalchemy.dialects.postgresql import UUID

from src.models.base import Base


class MemoryIncrement(Base):
    __tablename__ = "memory_increments"

    id = Column(UUID(as_uuid=True), primary_key=True)
    workspace_id = Column(UUID(as_uuid=True), nullable=False)
    total_num = Column(Integer, nullable=False)
    created_at = Column(DateTime)
    updated_at = Column(DateTime)
