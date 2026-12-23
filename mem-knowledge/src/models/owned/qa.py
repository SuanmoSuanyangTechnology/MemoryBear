"""独立问答库。生效数据集和检索代次由同一行控制，切换不会重写整库。"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ...infrastructure.database.manager import KnowledgeBase
from ...utils.datetime_utils import utcnow_naive


class QASettings(KnowledgeBase):
    __tablename__ = "qa_settings"
    __table_args__ = (
        CheckConstraint("version > 0", name="ck_qa_version"),
        CheckConstraint(
            "index_mode IN ('question_only','question_answer') AND "
            "question_index_mode IN ('combined','separate')",
            name="ck_qa_modes",
        ),
    )

    kb_id: Mapped[UUID] = mapped_column(ForeignKey("knowledges.id"), primary_key=True)
    tenant_id: Mapped[UUID]
    workspace_id: Mapped[UUID]
    dataset_id: Mapped[UUID] = mapped_column(default=uuid4)
    generation: Mapped[UUID] = mapped_column(default=uuid4)
    index_mode: Mapped[str] = mapped_column(String(24))
    question_index_mode: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(BigInteger, default=1)
    rebuild_id: Mapped[UUID | None]

    @property
    def config(self) -> dict[str, str]:
        return {"index_mode": self.index_mode, "question_index_mode": self.question_index_mode}


class QAEntry(KnowledgeBase):
    __tablename__ = "qa_entries"
    __table_args__ = (
        Index(
            "uq_qa_question",
            "kb_id",
            "dataset_id",
            "question_key",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "ix_qa_list",
            "kb_id",
            "dataset_id",
            "updated_at",
            "id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint("row_version > 0 AND content_revision > 0", name="ck_qa_revisions"),
        CheckConstraint(
            "index_status IN ('pending','indexing','ready','failed','disabled')",
            name="ck_qa_index_status",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    kb_id: Mapped[UUID] = mapped_column(ForeignKey("qa_settings.kb_id", ondelete="CASCADE"))
    dataset_id: Mapped[UUID]
    question_key: Mapped[str] = mapped_column(Text)
    standard_question: Mapped[str] = mapped_column(String(200))
    standard_answer: Mapped[str] = mapped_column(Text)
    similar_questions: Mapped[list[str]] = mapped_column(JSONB)
    negative_questions: Mapped[list[str]] = mapped_column(JSONB)
    source: Mapped[str] = mapped_column(Text)
    is_enabled: Mapped[bool]
    index_status: Mapped[str] = mapped_column(String(16))
    index_error: Mapped[str | None] = mapped_column(Text)
    row_version: Mapped[int] = mapped_column(BigInteger, default=1)
    content_revision: Mapped[int] = mapped_column(BigInteger, default=1)
    created_by: Mapped[UUID]
    updated_by: Mapped[UUID]
    created_at: Mapped[datetime] = mapped_column(default=utcnow_naive)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow_naive)
    deleted_at: Mapped[datetime | None]


class QAJob(KnowledgeBase):
    """每次确认只把一个预览提升为导入。执行令牌隔离超时后的迟到回执。"""

    __tablename__ = "qa_jobs"
    __table_args__ = (
        Index("ix_qa_due", "next_at", postgresql_where=text("next_at IS NOT NULL")),
        Index("ix_qa_jobs_kb", "kb_id", "kind"),
        Index(
            "uq_qa_request",
            "kb_id",
            "actor_id",
            "request_key",
            unique=True,
            postgresql_where=text("request_key IS NOT NULL"),
        ),
        Index(
            "uq_qa_import",
            "kb_id",
            unique=True,
            postgresql_where=text("kind='import' AND status IN ('pending','running')"),
        ),
        CheckConstraint(
            "kind IN ('preview','import','index','rebuild','cleanup')",
            name="ck_qa_job_kind",
        ),
        CheckConstraint(
            "status IN ('pending','running','succeeded','partially_succeeded','failed')",
            name="ck_qa_job_status",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    kb_id: Mapped[UUID] = mapped_column(ForeignKey("qa_settings.kb_id", ondelete="CASCADE"))
    actor_id: Mapped[UUID]
    kind: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(24), default="pending")
    args: Mapped[dict] = mapped_column(JSONB)
    progress: Mapped[dict] = mapped_column(JSONB, default=dict)
    request_key: Mapped[UUID | None]
    lease_token: Mapped[UUID | None]
    attempts: Mapped[int] = mapped_column(default=0)
    next_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow_naive)
