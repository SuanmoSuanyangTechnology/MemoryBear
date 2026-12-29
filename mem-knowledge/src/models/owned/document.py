"""Knowledge document model copied from the legacy API service."""

import uuid

from sqlalchemy import JSON, Boolean, Column, DateTime, Float, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import relationship

from ...infrastructure.database.manager import KnowledgeBase
from ...rag.parser_config import build_default_document_parser_config
from ...utils.datetime_utils import utcnow_naive


class Document(KnowledgeBase):
    __tablename__ = "documents"
    __table_args__ = (
        Index(
            "ix_documents_chunk_handoffs", "chunks_handoff_retry_at", "id",
            postgresql_where=text("cardinality(pending_handoffs) > 0"),
        ),
        Index(
            "ix_documents_chunk_deletion", "chunks_delete_requested_at", "id",
            postgresql_where=text("chunks_delete_requested_at IS NOT NULL"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    kb_id = Column(UUID(as_uuid=True), nullable=False, comment="knowledges.id")
    created_by = Column(UUID(as_uuid=True), nullable=False, comment="users.id")
    file_id = Column(UUID(as_uuid=True), nullable=False, comment="files.id")
    file_name = Column(String, index=True, nullable=False, comment="file name")
    file_ext = Column(String, index=True, nullable=False, comment="file extension")
    file_size = Column(Integer, default=0, comment="file size(byte)")
    file_meta = Column(JSON, nullable=False, default={})
    meta_data = Column(
        "meta_data",
        JSONB,
        nullable=False,
        default={},
        server_default="{}",
        comment="{field_name: value}",
    )
    parser_id = Column(String, index=True, nullable=False, comment="default parser ID")
    legacy_parser_config_snapshot = Column(
        "parser_config",
        JSON,
        nullable=False,
        default=build_default_document_parser_config,
        comment="Rollback snapshot; effective configuration lives in document_parser_configs",
    )
    chunk_num = Column(Integer, default=0, comment="chunk num")
    progress = Column(Float, default=0)
    progress_msg = Column(String, default="", comment="process message")
    process_begin_at = Column(DateTime, default=utcnow_naive)
    process_duration = Column(Float, default=0)
    run = Column(
        Integer,
        default=0,
        comment="start to run processing or cancel.(1: run it; 2: cancel)",
    )
    status = Column(Integer, default=1, comment="is it validate(0: wasted, 1: validate)")
    # 仅旧版先上传后配置的文件暂不决定分块组。历史记录为 NULL。
    chunk_policy_pending = Column(Boolean, nullable=True)
    chunks_initialized = Column(Boolean, nullable=False, server_default=text("false"))
    active_batch_id = Column(String(128))
    active_batch_mode = Column(String(8))
    active_batch_sealed_at = Column(DateTime)
    active_batch_handoffs = Column(ARRAY(Text), nullable=False, server_default=text("'{}'::text[]"))
    last_completed_batch_id = Column(String(128))
    pending_handoffs = Column(ARRAY(Text), nullable=False, server_default=text("'{}'::text[]"))
    chunks_handoff_retry_at = Column(DateTime)
    chunks_delete_requested_at = Column(DateTime)
    graph_source_batch_id = Column(String(128))
    created_at = Column(DateTime, default=utcnow_naive)
    updated_at = Column(DateTime, default=utcnow_naive)
    configuration = relationship(
        "DocumentParserConfig", uselist=False, lazy="selectin", viewonly=True
    )

    @property
    def parent_child_mode(self) -> bool:
        """Return whether the document uses parent-child chunk mode."""

        if self.configuration is None:
            raise ValueError("Document configuration has not been migrated")
        return self.configuration.chunk_method == "parent_child"

    @property
    def is_parent_child_mode(self) -> bool:
        """Return whether the document uses parent-child chunk mode."""

        return self.parent_child_mode
