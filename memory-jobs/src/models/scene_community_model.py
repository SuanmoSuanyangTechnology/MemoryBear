"""仅存储 PostgreSQL 事件元数据；节点文档保留在 Neo4j 中。"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    UUID,
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from src.models.base import Base


def utcnow_naive():
    return datetime.now(UTC).replace(tzinfo=None)


class OutboxEvent(Base):
    __tablename__ = "memory_storage_outbox_events"

    id = Column(UUID, primary_key=True)
    sequence = Column(BigInteger, Identity(), nullable=False)
    label = Column(String(64), nullable=False)
    node_id = Column(Text, nullable=False)
    operation = Column(String(20), nullable=False, server_default="upsert")
    status = Column(String(20), nullable=False, server_default="pending")
    attempt_count = Column(SmallInteger, nullable=False, server_default=text("0"))
    locked_by = Column(String(128))
    claim_token = Column(UUID)
    locked_at = Column(DateTime)
    heartbeat_at = Column(DateTime)
    last_error = Column(Text)
    created_at = Column(DateTime, nullable=False, default=utcnow_naive)
    updated_at = Column(
        DateTime,
        nullable=False,
        default=utcnow_naive,
        onupdate=utcnow_naive,
    )
    processed_at = Column(DateTime)
    failed_at = Column(DateTime)

    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_memory_storage_outbox_events"),
        UniqueConstraint("sequence", name="uq_memory_outbox_sequence"),
        CheckConstraint(
            "operation IN ('upsert', 'delete', 'draft_delete')",
            name="ck_memory_outbox_operation",
        ),
        CheckConstraint(
            "status IN ('pending', 'processing', 'processed', 'failed')",
            name="ck_memory_outbox_status",
        ),
        CheckConstraint(
            "attempt_count BETWEEN 0 AND 3",
            name="ck_memory_outbox_attempt_count",
        ),
        CheckConstraint(
            "length(label) > 0 AND length(node_id) > 0",
            name="ck_memory_outbox_node_identity",
        ),
        CheckConstraint(
            "(status = 'processing' AND locked_by IS NOT NULL AND claim_token IS NOT NULL "
            "AND locked_at IS NOT NULL AND heartbeat_at IS NOT NULL) OR "
            "(status <> 'processing' AND locked_by IS NULL AND claim_token IS NULL "
            "AND locked_at IS NULL AND heartbeat_at IS NULL)",
            name="ck_memory_outbox_claim_state",
        ),
        CheckConstraint(
            "(status = 'processed' AND processed_at IS NOT NULL AND failed_at IS NULL) OR "
            "(status = 'failed' AND failed_at IS NOT NULL AND processed_at IS NULL) OR "
            "(status IN ('pending', 'processing') AND processed_at IS NULL AND failed_at IS NULL)",
            name="ck_memory_outbox_terminal_times",
        ),
        Index(
            "ix_memory_outbox_pending",
            "sequence",
            postgresql_where=text("status = 'pending'"),
        ),
        Index("ix_memory_outbox_node", "label", "node_id", "sequence"),
        Index(
            "ix_memory_outbox_pending_node",
            "label",
            "node_id",
            "sequence",
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "uq_memory_outbox_processing_node",
            "label",
            "node_id",
            unique=True,
            postgresql_where=text("status = 'processing'"),
        ),
        Index(
            "ix_memory_outbox_heartbeat",
            "heartbeat_at",
            postgresql_where=text("status = 'processing'"),
        ),
        Index(
            "ix_memory_outbox_processed_cleanup",
            "processed_at",
            postgresql_where=text("status = 'processed'"),
        ),
        Index(
            "ix_memory_outbox_failed_cleanup",
            "failed_at",
            postgresql_where=text("status = 'failed'"),
        ),
    )


class MemoryEngineDisplayEvent(Base):
    """引擎展示事件表

    记录每一次有效引擎触发的结构化事件。

    两类触发链路：
    - 记忆写入（WritePipeline）：一轮最多三条基础事件
      （EXTRACTION / CROSS_MODAL / EMOTION），另有每条最终永久 Statement
      各一条 MEMORY_VALUE / PERMANENT_ADDED 增量事件；
    - Celery 定时/异步任务：一轮最多一条事件
      （FORGETTING 来自配额驱动的定时遗忘整理，REFLECTION 来自 Layer 2
      高频巡检或每日全量去重，SCENE_SUMMARY 来自场景摘要生成成功，
      MEMORY_VALUE / VALUE_EVALUATED 来自 GDS 拓扑评估任务）。

    engine_type 的取值范围只由代码约定，PG 没有枚举类型也没有 CHECK 约束，
    新增引擎类型不需要 migration。
    """

    __tablename__ = "memory_engine_display_records"

    id = Column(UUID(as_uuid=True), default=uuid.uuid4, primary_key=True)
    end_user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("end_users.id"),
        nullable=False,
    )
    # 冗余列：终端用户所属工作空间，支撑空间级聚合查询（免 JOIN end_users）。
    # nullable=True 兼容存量回填期与展示写入的容错语义（写入失败不影响主流程）。
    workspace_id = Column(
        UUID(as_uuid=True),
        nullable=True,
    )
    operation_id = Column(UUID(as_uuid=True), nullable=False)
    # EXTRACTION / CROSS_MODAL / EMOTION / FORGETTING / REFLECTION /
    # SCENE_SUMMARY / MEMORY_VALUE
    engine_type = Column(String(32), nullable=False)
    details = Column(JSONB, nullable=False, server_default="{}")
    occurred_at = Column(DateTime, nullable=False, default=utcnow_naive)  # naive UTC

    __table_args__ = (
        UniqueConstraint(
            "end_user_id",
            "engine_type",
            "operation_id",
            name="uq_engine_display_user_type_op",
        ),
        # 空间级聚合分页支撑：按 workspace_id 过滤 + occurred_at 时间窗/排序。
        # 用户级查询走唯一约束前导列 end_user_id，此处仅为 end_user_id 缺省的
        # 空间级路径服务。
        Index(
            "idx_engine_display_ws_occurred",
            "workspace_id",
            occurred_at.desc(),
        ),
    )
