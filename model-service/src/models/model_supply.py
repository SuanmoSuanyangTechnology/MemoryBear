"""Catalog sync and pricing entities owned by model-service.

These tables are created by the model-service Alembic chain. Their DDL is not
part of the enterprise host migration chain.
"""

from __future__ import annotations

import uuid

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from ..utils.datetime_utils import utcnow_naive
from .base import ServiceBase


class ModelCatalogSyncJob(ServiceBase):
    __tablename__ = "model_catalog_sync_jobs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    requested_by = Column(UUID(as_uuid=True), nullable=False)
    status = Column(String(20), nullable=False, default="pending", server_default="pending")
    created_at = Column(DateTime, nullable=False, default=utcnow_naive)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    lease_owner = Column(String(128), nullable=True)
    lease_until = Column(DateTime, nullable=True)
    counts = Column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    error_message = Column(Text, nullable=True)

    __table_args__ = (
        Index("ix_model_catalog_sync_jobs_status_created", "status", "created_at"),
        Index("ix_model_catalog_sync_jobs_lease_until", "lease_until"),
        Index(
            "uq_model_catalog_sync_active",
            "id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
    )


class ModelCatalogSyncItem(ServiceBase):
    __tablename__ = "model_catalog_sync_items"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    job_id = Column(
        UUID(as_uuid=True),
        ForeignKey("model_catalog_sync_jobs.id", ondelete="CASCADE"),
        nullable=False,
    )
    upstream_catalog_id = Column(UUID(as_uuid=True), nullable=False)
    model_base_id = Column(
        UUID(as_uuid=True), ForeignKey("model_bases.id"), nullable=True, index=True
    )
    change_type = Column(String(16), nullable=False)
    before_snapshot = Column(JSONB, nullable=True)
    after_snapshot = Column(JSONB, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "job_id", "upstream_catalog_id", name="uq_model_catalog_sync_item_job_upstream"
        ),
        Index("ix_model_catalog_sync_items_job_change", "job_id", "change_type"),
    )


class ModelPriceVersion(ServiceBase):
    __tablename__ = "model_price_versions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    model_base_id = Column(
        UUID(as_uuid=True), ForeignKey("model_bases.id"), nullable=False
    )
    version = Column(Integer, nullable=False)
    billing_type = Column(String(32), nullable=False)
    pricing_mode = Column(String(16), nullable=False)
    markup_rate = Column(Numeric(18, 9), nullable=True)
    cost_prices = Column(JSONB, nullable=True)
    cost_synced_at = Column(DateTime, nullable=True)
    sale_prices = Column(JSONB, nullable=True)
    unit_bases = Column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    currency = Column(String(3), nullable=False, default="CNY", server_default="CNY")
    effective_at = Column(DateTime, nullable=False)
    finalized_at = Column(DateTime, nullable=True)
    created_by = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow_naive)
    remark = Column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("model_base_id", "version", name="uq_model_price_version_base_version"),
        UniqueConstraint(
            "model_base_id",
            "billing_type",
            "effective_at",
            name="uq_model_price_version_effective",
        ),
        Index("ix_model_price_versions_pending", "finalized_at", "effective_at"),
    )


__all__ = [
    "ModelCatalogSyncItem",
    "ModelCatalogSyncJob",
    "ModelPriceVersion",
]
