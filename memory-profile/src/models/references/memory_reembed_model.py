"""Minimal read/write mappings for the re-embedding state machine.

``memory_reembed_jobs`` / ``memory_reembed_job_users`` are owned by the API
migration chain. The workspace module uses them here: it creates jobs on behalf
of the workspace service, lists a job's per-user rows, and performs manual
retries (reopen the job, requeue terminal-failed rows). The mappings keep only
the columns those paths need; a wider mapping would invite callers to depend on
fields this service does not own.

Declare the DDL's ``server_default`` on every NOT NULL column that the write
paths do not always assign. SQLAlchemy adds an explicit NULL to the INSERT for
each mapped column that has neither a Python nor a server default
(``_collect_insert_commands``), and an explicit NULL bypasses the column's
database default — omitting the declaration turns "the database fills this in"
into a NOT NULL violation at commit.

Like every reference mapping here, no foreign keys, no relationships, and no
participation in migration metadata.
"""

from sqlalchemy import BigInteger, Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID

from src.models.base import ReadOnlyBase


class MemoryReembedJobRow(ReadOnlyBase):
    __tablename__ = "memory_reembed_jobs"

    id = Column(UUID(as_uuid=True), primary_key=True)
    workspace_id = Column(UUID(as_uuid=True), nullable=False)
    tenant_id = Column(UUID(as_uuid=True), nullable=False)
    #: Both slots store ``model_configs.id`` as text.
    old_embedding_config_id = Column(String, nullable=True)
    new_embedding_config_id = Column(String, nullable=False)
    status = Column(
        String, nullable=False, default="pending", server_default="pending"
    )
    old_model_name = Column(String, nullable=True)
    new_model_name = Column(String, nullable=True)
    total_end_users = Column(Integer, nullable=False, default=0, server_default="0")
    processed_end_users = Column(Integer, nullable=False, default=0, server_default="0")
    #: Node-level failure count; the detail payload exposes it as "damage size".
    failed_nodes = Column(BigInteger, nullable=False, default=0, server_default="0")
    created_by_user_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime, nullable=False)
    started_at = Column(DateTime, nullable=True)
    #: Set when the job reaches a terminal state; "current job" visibility ages off it.
    finished_at = Column(DateTime, nullable=True)
    #: Last failure reason. Manual retry reopens the job and must clear it.
    error = Column(Text, nullable=True)


class MemoryReembedJobUserRow(ReadOnlyBase):
    __tablename__ = "memory_reembed_job_users"

    id = Column(UUID(as_uuid=True), primary_key=True)
    job_id = Column(UUID(as_uuid=True), nullable=False)
    end_user_id = Column(String, nullable=False)
    status = Column(
        String, nullable=False, default="pending", server_default="pending"
    )
    #: Retry budget spent so far; terminal failure is decided by this plus status.
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    total_nodes = Column(Integer, nullable=False, default=0, server_default="0")
    processed_nodes = Column(Integer, nullable=False, default=0, server_default="0")
    failed_nodes = Column(Integer, nullable=False, default=0, server_default="0")
    last_error = Column(Text, nullable=True)
    #: Renewed on every page; a stale ``running`` row means its worker died.
    updated_at = Column(DateTime, nullable=False)
