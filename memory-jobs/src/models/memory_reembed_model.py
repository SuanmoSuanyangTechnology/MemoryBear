"""Host-owned re-embed job state tables.

The API migration chain owns ``memory_reembed_jobs`` /
``memory_reembed_job_users``; this service only maps them (no DDL).
Foreign keys (``workspaces`` / ``tenants`` / cascade on ``job_id``) are
deliberately omitted from this reference mapping because memory-jobs runs no
DDL and does not register the ``tenants`` table; unique/check/index metadata
that the service queries rely on is mirrored below.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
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

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed')",
            name="ck_memory_reembed_jobs_status",
        ),
        CheckConstraint(
            "processed_end_users <= total_end_users",
            name="ck_memory_reembed_jobs_end_user_progress",
        ),
        Index(
            "ix_memory_reembed_jobs_workspace_created",
            "workspace_id",
            "created_at",
        ),
        Index(
            "ix_memory_reembed_jobs_active",
            "workspace_id",
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
    )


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

    __table_args__ = (
        UniqueConstraint(
            "job_id",
            "end_user_id",
            name="uq_memory_reembed_job_users_scope",
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'done', 'failed')",
            name="ck_memory_reembed_job_users_status",
        ),
        CheckConstraint(
            "attempts >= 0",
            name="ck_memory_reembed_job_users_attempts",
        ),
        Index(
            "ix_memory_reembed_job_users_pending",
            "job_id",
            "status",
        ),
    )


__all__ = ["MemoryReembedJob", "MemoryReembedJobUser"]
