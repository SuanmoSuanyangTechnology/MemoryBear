"""Host-owned re-embed job state tables.

The API migration chain owns ``memory_reembed_jobs`` /
``memory_reembed_job_users``; this service only maps them (no DDL).
"""

from __future__ import annotations

from sqlalchemy import BigInteger, Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID

from src.models.base import Base


class MemoryReembedJob(Base):
    __tablename__ = "memory_reembed_jobs"

    id = Column(UUID(as_uuid=True), primary_key=True)
    workspace_id = Column(UUID(as_uuid=True), nullable=False, index=True)
    tenant_id = Column(UUID(as_uuid=True), nullable=False)
    old_embedding_config_id = Column(String, nullable=True)
    new_embedding_config_id = Column(String, nullable=False)
    old_model_name = Column(String, nullable=True)
    new_model_name = Column(String, nullable=True)
    status = Column(
        String,
        nullable=False,
        default="pending",
        server_default="pending",
        index=True,
    )
    total_end_users = Column(Integer, nullable=False, default=0, server_default="0")
    processed_end_users = Column(Integer, nullable=False, default=0, server_default="0")
    total_nodes = Column(BigInteger, nullable=False, default=0, server_default="0")
    processed_nodes = Column(BigInteger, nullable=False, default=0, server_default="0")
    failed_nodes = Column(BigInteger, nullable=False, default=0, server_default="0")
    error = Column(Text, nullable=True)
    created_by_user_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime, nullable=False)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)


class MemoryReembedJobUser(Base):
    __tablename__ = "memory_reembed_job_users"

    id = Column(UUID(as_uuid=True), primary_key=True)
    job_id = Column(UUID(as_uuid=True), nullable=False)
    end_user_id = Column(String, nullable=False)
    status = Column(
        String,
        nullable=False,
        default="pending",
        server_default="pending",
    )
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    total_nodes = Column(Integer, nullable=False, default=0, server_default="0")
    processed_nodes = Column(Integer, nullable=False, default=0, server_default="0")
    failed_nodes = Column(Integer, nullable=False, default=0, server_default="0")
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)


__all__ = ["MemoryReembedJob", "MemoryReembedJobUser"]
