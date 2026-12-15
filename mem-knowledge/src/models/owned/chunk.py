"""逻辑分块和该行的 Elasticsearch 索引进度。"""

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID

from ...infrastructure.database.manager import KnowledgeBase


class Chunk(KnowledgeBase):
    __tablename__ = "chunks"

    document_id = Column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="RESTRICT"), primary_key=True
    )
    chunk_id = Column(String(256), primary_key=True)
    knowledge_id = Column(UUID(as_uuid=True), nullable=False)
    sort_id = Column(BigInteger, nullable=False)
    content = Column(JSON, nullable=False)
    status = Column(Integer, nullable=False)
    is_enabled = Column(Boolean, nullable=False)
    chunk_type = Column(String(16))
    block_type = Column(String(16))
    parent_id = Column(String(256))
    source_chunk_id = Column(String(256))
    batch_id = Column(String(128))
    question = Column(Text)
    answer = Column(Text)
    asset_file_ids = Column(ARRAY(Text), nullable=False, server_default=text("'{}'::text[]"))
    vision_text = Column(Text)
    heading = Column(Text)

    revision = Column(BigInteger, nullable=False, server_default="0")
    indexed_revision = Column(BigInteger)
    target_generation = Column(UUID(as_uuid=True))
    target_revision = Column(BigInteger)
    index_status = Column(String(16), nullable=False)
    index_attempts = Column(Integer, nullable=False, server_default="0")
    next_index_at = Column(DateTime)
    lease_token = Column(UUID(as_uuid=True))
    lease_expires_at = Column(DateTime)
    index_error = Column(Text)
    index_profile_key = Column(String(64))
    es_issued_slots = Column(ARRAY(Text), nullable=False, server_default=text("'{}'::text[]"))
    counted_in_document = Column(Boolean, nullable=False, server_default=text("false"))
    deleted = Column(Boolean, nullable=False, server_default=text("false"))
    updated_at = Column(DateTime, nullable=False)

    __table_args__ = (
        CheckConstraint("json_typeof(content) = 'string'", name="ck_chunks_content_string"),
        CheckConstraint("cardinality(asset_file_ids) <= 10", name="ck_chunks_asset_limit"),
        CheckConstraint("cardinality(es_issued_slots) <= 13", name="ck_chunks_slot_limit"),
        CheckConstraint(
            "index_status IN ('pending','indexing','done','failed','not_required')",
            name="ck_chunks_index_status",
        ),
        Index("ix_chunks_manage", "knowledge_id", "document_id", "deleted", "sort_id", "chunk_id"),
        Index("ix_chunks_document_batch", "document_id", "batch_id", "deleted", "index_status"),
        Index(
            "ix_chunks_pending",
            "next_index_at",
            "document_id",
            "chunk_id",
            postgresql_where=text("index_status = 'pending'"),
        ),
        Index(
            "ix_chunks_expired",
            "lease_expires_at",
            "document_id",
            "chunk_id",
            postgresql_where=text("index_status = 'indexing'"),
        ),
    )
