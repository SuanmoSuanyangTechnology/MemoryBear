"""Add logical call start and batch index to model usage records.

Revision ID: f2a7c9d1b4e5
Revises: 9c4b7e2a1d63
Create Date: 2026-12-25 10:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = "f2a7c9d1b4e5"
down_revision = "9c4b7e2a1d63"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("model_usage_records", sa.Column("started_at", sa.DateTime(), nullable=True))
    op.add_column("model_usage_records", sa.Column("batch_index", sa.Integer(), nullable=True))
    op.create_index(
        "uq_usage_invocation_batch_attempt",
        "model_usage_records",
        ["tenant_id", "invocation_id", "batch_index", "attempts"],
        unique=True,
        postgresql_where=sa.text("invocation_id IS NOT NULL AND batch_index IS NOT NULL"),
    )
    op.drop_constraint("ck_channel_custom_protocol", "model_channels", type_="check")
    op.alter_column("model_channels", "custom_protocol", new_column_name="protocol")
    op.create_check_constraint(
        "ck_channel_protocol",
        "model_channels",
        "(source = 'custom') = (protocol IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_channel_protocol", "model_channels", type_="check")
    op.alter_column("model_channels", "protocol", new_column_name="custom_protocol")
    op.create_check_constraint(
        "ck_channel_custom_protocol",
        "model_channels",
        "(source = 'custom') = (custom_protocol IS NOT NULL)",
    )
    op.drop_index("uq_usage_invocation_batch_attempt", table_name="model_usage_records")
    op.drop_column("model_usage_records", "batch_index")
    op.drop_column("model_usage_records", "started_at")
