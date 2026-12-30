"""文档清理与按库重建的持久进度。资源删除后仍保留清理凭据。"""

from enum import StrEnum

from sqlalchemy import Column, DateTime, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import UUID

from ...infrastructure.database.manager import KnowledgeBase
from ...utils.datetime_utils import utcnow_naive


class JobLease:
    lease_token = Column(UUID(as_uuid=True))
    lease_expires_at = Column(DateTime)
    next_at = Column(DateTime)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    error_type = Column(String(128))
    updated_at = Column(DateTime, nullable=False, default=utcnow_naive, onupdate=utcnow_naive)


class ChunkCleanup(JobLease, KnowledgeBase):
    __tablename__ = "chunk_document_cleanups"
    document_id = Column(UUID(as_uuid=True), primary_key=True)
    knowledge_id = Column(UUID(as_uuid=True), nullable=False)
    stage = Column(String(24), nullable=False)
    graph_requested_at = Column(DateTime)
    graph_completed_at = Column(DateTime)
    completed_at = Column(DateTime)
    __table_args__ = (
        Index(
            "ix_chunk_cleanup_pending",
            "next_at",
            "document_id",
            postgresql_where=text("completed_at IS NULL"),
        ),
    )


class KnnStage(StrEnum):
    """同模型索引迁移复用每库唯一任务行，旧 Worker 只领取 pending。"""

    BUILDING = "knn_building"
    READY = "knn_ready"
    SWITCHING = "knn_switching"
    WATCHING = "knn_watching"
    REVERTING = "knn_reverting"
    FAILED = "knn_failed"
    WATCH_FAILED = "knn_watch_failed"
    FINISHED = "knn_finished"
    REVERTED = "knn_reverted"
    CANCELLED = "knn_cancelled"


KNN_FORWARD = (KnnStage.BUILDING, KnnStage.READY, KnnStage.SWITCHING)
KNN_REVERSE = (KnnStage.WATCHING, KnnStage.REVERTING)
KNN_BUSY = (*KNN_FORWARD, *KNN_REVERSE, KnnStage.FAILED, KnnStage.WATCH_FAILED)


class ChunkIndexBuild(JobLease, KnowledgeBase):
    __tablename__ = "chunk_index_builds"
    knowledge_id = Column(UUID(as_uuid=True), primary_key=True)
    generation = Column(UUID(as_uuid=True), nullable=False)
    source_embedding_id = Column(UUID(as_uuid=True))
    target_embedding_id = Column(UUID(as_uuid=True), nullable=False)
    source_index = Column(String(255), nullable=False)
    target_index = Column(String(255), nullable=False)
    status = Column(String(24), nullable=False)
    __table_args__ = (
        Index(
            "ix_chunk_build_pending",
            "next_at",
            "knowledge_id",
            postgresql_where=text("status = 'pending'"),
        ),
    )
