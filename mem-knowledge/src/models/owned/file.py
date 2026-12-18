"""Knowledge file model copied from the legacy API service."""

import uuid

from sqlalchemy import ARRAY, Column, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID

from ...infrastructure.database.manager import KnowledgeBase
from ...utils.datetime_utils import utcnow_naive
from .chunk_jobs import JobLease

FILE_ROLE_SOURCE = "source"
FILE_ROLE_DERIVED_IMAGE = "derived_image"


class File(KnowledgeBase):
    __tablename__ = "files"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    kb_id = Column(UUID(as_uuid=True), nullable=False, comment="knowledges.id")
    created_by = Column(UUID(as_uuid=True), nullable=False, comment="users.id")
    parent_id = Column(
        UUID(as_uuid=True),
        nullable=True,
        default=None,
        comment="parent folder id",
    )
    file_name = Column(
        String,
        index=True,
        nullable=False,
        comment="file name or folder name,default folder name is /",
    )
    file_ext = Column(
        String,
        index=True,
        nullable=False,
        comment="file extension:folder|pdf",
    )
    file_size = Column(Integer, default=0, comment="file size(byte)")
    file_url = Column(
        String,
        index=True,
        nullable=True,
        comment="file comes from a website url",
    )
    file_key = Column(
        String(512),
        nullable=True,
        index=True,
        comment="storage file key for FileStorageService",
    )
    file_role = Column(
        String(32),
        nullable=False,
        default=FILE_ROLE_SOURCE,
        server_default=FILE_ROLE_SOURCE,
        index=True,
        comment="source or derived_image",
    )
    source_document_id = Column(
        UUID(as_uuid=True),
        nullable=True,
        index=True,
        comment="documents.id for a derived image asset",
    )
    created_at = Column(DateTime, default=utcnow_naive)


class FileCleanup(JobLease, KnowledgeBase):
    """与无引用文件登记的删除同时落库，最后一个对象删除确认后移除。"""

    __tablename__ = "knowledge_file_cleanups"
    file_id = Column(UUID(as_uuid=True), primary_key=True)
    knowledge_id = Column(UUID(as_uuid=True), nullable=False)
    storage_keys = Column(ARRAY(Text), nullable=False)
    __table_args__ = (Index("ix_knowledge_file_cleanups_due", "next_at", "lease_expires_at"),)


class UploadFingerprint(KnowledgeBase):
    __tablename__ = "knowledge_upload_fingerprints"
    __table_args__ = (Index("ix_knowledge_upload_fingerprints_kb_digest", "kb_id", "digest"),)

    file_id = Column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), primary_key=True,
    )
    kb_id = Column(UUID(as_uuid=True), nullable=False)
    digest = Column(String(64), nullable=False)
