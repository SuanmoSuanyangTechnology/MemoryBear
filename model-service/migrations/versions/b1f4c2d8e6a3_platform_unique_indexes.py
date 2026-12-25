"""Add platform model config and active catalog sync unique indexes.

Revision ID: b1f4c2d8e6a3
Revises: f2a7c9d1b4e5
Create Date: 2026-12-25 12:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = "b1f4c2d8e6a3"
down_revision = "f2a7c9d1b4e5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "uq_platform_tenant_model",
        "model_configs",
        ["tenant_id", "model_id", "provider"],
        unique=True,
        postgresql_where=sa.text("channel_id IS NULL"),
    )
    op.create_index(
        "uq_model_catalog_sync_active",
        "model_catalog_sync_jobs",
        ["id"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'running')"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_model_catalog_sync_active",
        table_name="model_catalog_sync_jobs",
        postgresql_where=sa.text("status IN ('pending', 'running')"),
    )
    op.drop_index(
        "uq_platform_tenant_model",
        table_name="model_configs",
        postgresql_where=sa.text("channel_id IS NULL"),
    )
