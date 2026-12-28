"""文档处理摘要。只存可供管理端读取的状态，不保存文档内容或调用载荷。"""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ...infrastructure.database.manager import KnowledgeBase
from ...utils.datetime_utils import utcnow_naive


class DocumentProcessingRun(KnowledgeBase):
    __tablename__ = "document_processing_runs"
    __table_args__ = (
        UniqueConstraint("document_id", "source_batch_id", name="uq_doc_run_batch"),
        UniqueConstraint("document_id", "run_seq", name="uq_doc_run_seq"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    kb_id: Mapped[uuid.UUID]
    workspace_id: Mapped[uuid.UUID]
    tenant_id: Mapped[uuid.UUID]
    source_batch_id: Mapped[str] = mapped_column(String(128))
    run_seq: Mapped[int]
    revision: Mapped[int] = mapped_column(BigInteger, default=1)
    document_status: Mapped[str] = mapped_column(String(24), default="pending")
    task_status: Mapped[str] = mapped_column(String(24), default="pending")
    current_stage: Mapped[str | None] = mapped_column(String(24))
    status_detail: Mapped[str | None] = mapped_column(String(32))
    attempt: Mapped[int] = mapped_column(default=0)
    queued_at: Mapped[datetime] = mapped_column(default=utcnow_naive)
    started_at: Mapped[datetime | None]
    ingest_finished_at: Mapped[datetime | None]
    error_code: Mapped[str | None] = mapped_column(String(80))
    wiki_version: Mapped[int | None] = mapped_column(BigInteger)
    trace_id: Mapped[str | None] = mapped_column(String(32))
    parent_span_id: Mapped[str | None] = mapped_column(String(16))


class DocumentProcessingStage(KnowledgeBase):
    __tablename__ = "document_processing_stages"

    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("document_processing_runs.run_id", ondelete="CASCADE"),
        primary_key=True,
    )
    stage_code: Mapped[str] = mapped_column(String(24), primary_key=True)
    parent_stage_code: Mapped[str | None] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(24), default="pending")
    started_at: Mapped[datetime | None]
    ended_at: Mapped[datetime | None]
    attempt_count: Mapped[int] = mapped_column(default=0)
    error_code: Mapped[str | None] = mapped_column(String(80))
