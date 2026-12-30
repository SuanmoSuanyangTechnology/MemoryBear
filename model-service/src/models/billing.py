"""Model-owned snapshots. The ops ledger is linked by identifier, never a cross-service FK."""
from uuid import uuid4

from sqlalchemy import (BigInteger, CHAR, CheckConstraint, Column, DateTime, Index,
                        Integer, JSON, Numeric, String, Text, UUID, text)
from sqlalchemy.dialects.postgresql import JSONB

from .base import ServiceBase, utcnow_naive

SNAPSHOT = JSONB().with_variant(JSON(), 'sqlite')


class ModelBillingDetail(ServiceBase):
    __tablename__ = 'model_billing_details'

    id = Column(UUID, primary_key=True, default=uuid4)
    usage_record_id = Column(BigInteger, nullable=False, unique=True)
    event_id = Column(UUID, nullable=False)
    tenant_id = Column(UUID, nullable=False)
    config_id = Column(UUID, nullable=False)
    public_model_name = Column(String(255), nullable=False)
    billing_type = Column(String(32), nullable=False)
    business_source = Column(String(32))
    usage_details = Column(SNAPSHOT, nullable=False)
    unit_prices = Column(SNAPSHOT, nullable=False)
    input_tokens = Column(BigInteger)
    output_tokens = Column(BigInteger)
    price_version_id = Column(UUID, nullable=False)
    amount = Column(Numeric(30, 12), nullable=False)
    currency = Column(CHAR(3), nullable=False, default='CNY')
    status = Column(String(16), nullable=False, default='pending')
    ledger_entry_id = Column(UUID, unique=True)
    retry_count = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, nullable=False, default=utcnow_naive)
    updated_at = Column(DateTime, nullable=False, default=utcnow_naive, onupdate=utcnow_naive)
    __table_args__ = (
        CheckConstraint('amount >= 0', name='ck_model_bill_amount'),
        CheckConstraint("status IN ('pending','billed','failed')", name='ck_model_bill_status'),
        CheckConstraint("(status = 'billed' AND amount > 0) = (ledger_entry_id IS NOT NULL)",
                        name='ck_model_bill_link'),
        Index('ix_model_bill_tenant_time', 'tenant_id', 'created_at', 'id'),
        Index('ix_model_bill_tenant_event', 'tenant_id', 'event_id'),
        Index('ix_model_bill_recovery', 'status', 'updated_at'),
    )


class ModelBillingException(ServiceBase):
    __tablename__ = 'model_billing_exceptions'

    id = Column(UUID, primary_key=True, default=uuid4)
    usage_record_id = Column(BigInteger, nullable=False)
    event_id = Column(UUID, nullable=False)
    tenant_id = Column(UUID, nullable=False)
    reason = Column(String(32), nullable=False)
    payload = Column(SNAPSHOT)
    status = Column(String(16), nullable=False, default='open')
    retry_count = Column(Integer, nullable=False, default=0)
    last_error = Column(Text)
    created_at = Column(DateTime, nullable=False, default=utcnow_naive)
    updated_at = Column(DateTime, nullable=False, default=utcnow_naive, onupdate=utcnow_naive)
    __table_args__ = (
        CheckConstraint("status IN ('open','retrying','resolved','manual')", name='ck_model_bill_issue_status'),
        Index('uq_model_bill_issue_unresolved', 'usage_record_id', 'reason', unique=True,
              postgresql_where=text("status <> 'resolved'"), sqlite_where=text("status <> 'resolved'")),
        Index('ix_model_bill_issue_scan', 'status', 'updated_at'),
        Index('ix_model_bill_issue_tenant_event', 'tenant_id', 'event_id'),
    )
