from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from ..utils.datetime_utils import utcnow_naive
from .base import ServiceBase

# 与预写查询共用固定条件，保证 PostgreSQL 通用执行计划也能使用部分索引。
UNSETTLED_USAGE_FILTER = text(
    "metering_state IN ('pending', 'ready', 'review') "
    "AND metering_detail ->> 'settled_at' IS NULL"
)


class ModelUsageRecord(ServiceBase):
    """模型调用用量记录（spec §13.3）：计量 stream 消费落表，兼 least-used 选路状态真源。"""

    __tablename__ = "model_usage_records"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    event_id = Column(UUID(as_uuid=True), nullable=False)
    source_service = Column(String(32), nullable=False)
    tenant_id = Column(UUID(as_uuid=True), nullable=False)
    config_id = Column(UUID(as_uuid=True), nullable=False)
    channel_id = Column(UUID(as_uuid=True), nullable=True)
    resource_type = Column(String(32), nullable=True)
    resource_id = Column(UUID(as_uuid=True), nullable=True)
    provider = Column(String(50), nullable=False)
    model_name = Column(String(255), nullable=False)
    capability = Column(String(32), nullable=False)
    stream = Column(Boolean, nullable=False, default=False)
    input_tokens = Column(BigInteger, nullable=True)
    output_tokens = Column(BigInteger, nullable=True)
    images_count = Column(Integer, nullable=True)
    latency_ms = Column(Integer, nullable=False)
    status = Column(String(20), nullable=False)
    error_type = Column(String(64), nullable=True)
    attempts = Column(SmallInteger, nullable=False, default=1)
    request_id = Column(String(64), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow_naive)

    price_version_id = Column(Text)
    metering_state = Column(String(20))
    metering_detail = Column(JSONB(none_as_null=True))
    invocation_id = Column(UUID(as_uuid=True))
    call_status = Column(String(20))
    call_completed_at = Column(DateTime)
    started_at = Column(DateTime)
    batch_index = Column(Integer)

    __table_args__ = (
        Index(
            "uq_usage_one_call_result", "invocation_id", unique=True,
            postgresql_where=text("invocation_id IS NOT NULL AND call_status IS NOT NULL"),
        ),
        Index(
            "uq_usage_invocation_batch_attempt",
            "tenant_id",
            "invocation_id",
            "batch_index",
            "attempts",
            unique=True,
            postgresql_where=text("invocation_id IS NOT NULL AND batch_index IS NOT NULL"),
        ),
        Index("ix_usage_ready", "id", postgresql_where=text("metering_state = 'ready'")),
        Index("ix_usage_unsettled_tenant", "tenant_id", postgresql_where=UNSETTLED_USAGE_FILTER),
        Index(
            "ix_usage_pending", "created_at", "id",
            postgresql_where=text("metering_state = 'pending'"),
        ),
        UniqueConstraint("event_id", name="uq_model_usage_records_event_id"),
        Index("ix_usage_tenant_time", "tenant_id", created_at.desc()),
        Index("ix_usage_channel_time", "channel_id", created_at.desc()),
        Index("ix_usage_model_time", "provider", "model_name", created_at.desc()),
        Index(
            "ix_usage_resource_time",
            "tenant_id",
            "resource_type",
            "resource_id",
            created_at.desc(),
        ),
    )
