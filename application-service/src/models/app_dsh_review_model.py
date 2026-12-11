import uuid

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSON, UUID

from ..utils.datetime_utils import utcnow_naive
from .base import ServiceBase as Base


class AppDshReview(Base):
    """Builder-plane trace rows for dsh_agent applications.

    One row per test run, evaluation or review decision. Evaluations and
    reviews additionally pin a ``config_snapshot`` of the draft so a later
    draft change invalidates the evidence and re-arms the publish gate.
    """

    __tablename__ = "app_dsh_reviews"
    __table_args__ = (
        Index("ix_app_dsh_reviews_app_kind_created", "app_id", "kind", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    # The composite (app_id, kind, created_at) index serves app_id lookups.
    app_id = Column(UUID(as_uuid=True), ForeignKey("apps.id"), nullable=False)
    workspace_id = Column(UUID(as_uuid=True), nullable=False, index=True)

    # kind: test_run | evaluation | review
    kind = Column(String(20), nullable=False)
    # status: completed | passed | failed | pending | approved | rejected
    status = Column(String(20), nullable=False)
    score = Column(Integer, nullable=True)
    rubric = Column(JSON, default=dict, comment="评分维度明细（仅 evaluation）")
    result = Column(JSON, default=dict, comment="试运行输出、裁判原文或审核意见快照")
    config_snapshot = Column(JSON, default=dict, comment="提交时草稿配置快照")

    requested_by = Column(UUID(as_uuid=True), nullable=True, comment="users.id")
    decided_by = Column(UUID(as_uuid=True), nullable=True, comment="审核人 users.id")
    notes = Column(Text, nullable=True)

    created_at = Column(DateTime, default=utcnow_naive, index=True)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive)

    def __repr__(self):
        return (
            f"<AppDshReview(id={self.id}, app_id={self.app_id}, "
            f"kind={self.kind}, status={self.status})>"
        )
