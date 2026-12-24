"""模型计费明细与计费异常表。

按 ORM 定义新增 model_billing_details、model_billing_exceptions 两张表。
两表与 ops-service 账本通过标识关联，不建跨服务外键。
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "9c4b7e2a1d63"
down_revision = "34d61a8b129f"
branch_labels = None
depends_on = None

_SNAPSHOT = postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "model_billing_details",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("usage_record_id", sa.BigInteger(), nullable=False),
        sa.Column("event_id", sa.UUID(), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("config_id", sa.UUID(), nullable=False),
        sa.Column("public_model_name", sa.String(length=255), nullable=False),
        sa.Column("billing_type", sa.String(length=32), nullable=False),
        sa.Column("business_source", sa.String(length=32), nullable=True),
        sa.Column("usage_details", _SNAPSHOT, nullable=False),
        sa.Column("unit_prices", _SNAPSHOT, nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), nullable=True),
        sa.Column("output_tokens", sa.BigInteger(), nullable=True),
        sa.Column("price_version_id", sa.UUID(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=30, scale=12), nullable=False),
        sa.Column("currency", sa.CHAR(length=3), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("ledger_entry_id", sa.UUID(), nullable=True),
        sa.Column("retry_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("amount >= 0", name="ck_model_bill_amount"),
        sa.CheckConstraint("status IN ('pending','billed','failed')", name="ck_model_bill_status"),
        sa.CheckConstraint(
            "(status = 'billed' AND amount > 0) = (ledger_entry_id IS NOT NULL)",
            name="ck_model_bill_link",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("usage_record_id"),
        sa.UniqueConstraint("ledger_entry_id"),
    )
    op.create_index("ix_model_bill_tenant_time", "model_billing_details", ["tenant_id", "created_at", "id"], unique=False)
    op.create_index("ix_model_bill_tenant_event", "model_billing_details", ["tenant_id", "event_id"], unique=False)
    op.create_index("ix_model_bill_recovery", "model_billing_details", ["status", "updated_at"], unique=False)

    op.create_table(
        "model_billing_exceptions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("usage_record_id", sa.BigInteger(), nullable=False),
        sa.Column("event_id", sa.UUID(), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column("payload", _SNAPSHOT, nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("retry_count", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("status IN ('open','retrying','resolved','manual')", name="ck_model_bill_issue_status"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_model_bill_issue_unresolved", "model_billing_exceptions", ["usage_record_id", "reason"],
        unique=True,
        postgresql_where=sa.text("status <> 'resolved'"),
        sqlite_where=sa.text("status <> 'resolved'"),
    )
    op.create_index("ix_model_bill_issue_scan", "model_billing_exceptions", ["status", "updated_at"], unique=False)
    op.create_index("ix_model_bill_issue_tenant_event", "model_billing_exceptions", ["tenant_id", "event_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_model_bill_issue_tenant_event", table_name="model_billing_exceptions")
    op.drop_index("ix_model_bill_issue_scan", table_name="model_billing_exceptions")
    op.drop_index("uq_model_bill_issue_unresolved", table_name="model_billing_exceptions")
    op.drop_table("model_billing_exceptions")
    op.drop_index("ix_model_bill_recovery", table_name="model_billing_details")
    op.drop_index("ix_model_bill_tenant_event", table_name="model_billing_details")
    op.drop_index("ix_model_bill_tenant_time", table_name="model_billing_details")
    op.drop_table("model_billing_details")
