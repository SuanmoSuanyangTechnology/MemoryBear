"""agent-runtime-adapter baseline: runtime_sessions binding table.

Revision ID: 0001_runtime_sessions
Revises:
Create Date: 2026-12-09

The chain owns only this table; the remote runtime keeps engine sessions,
trajectories and sandboxes on its own side. Rolling back the feature means
dropping this table — there is no external dependency on it.
"""

import sqlalchemy as sa
from alembic import op

revision = "0001_runtime_sessions"
down_revision = None
branch_labels = None
depends_on = None

_INDEXES = ("tenant_id", "workspace_id", "user_id", "updated_at")


def upgrade() -> None:
    op.create_table(
        "runtime_sessions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("workspace_id", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column(
            "target_type",
            sa.String(length=16),
            server_default="runtime",
            nullable=False,
        ),
        sa.Column("app_id", sa.String(length=36), nullable=True),
        sa.Column("model_config_id", sa.String(length=36), nullable=False),
        sa.Column("engine_session_id", sa.String(length=64), nullable=True),
        sa.Column(
            "runtime_session_status",
            sa.String(length=24),
            server_default="idle",
            nullable=False,
        ),
        sa.Column(
            "require_approval_tools",
            sa.Text(),
            server_default="[]",
            nullable=False,
        ),
        sa.Column("token_expires_at", sa.BigInteger(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "engine_session_id", name="uq_runtime_sessions_engine_session_id"
        ),
    )
    for column in _INDEXES:
        op.create_index(
            f"ix_runtime_sessions_{column}", "runtime_sessions", [column]
        )


def downgrade() -> None:
    op.drop_table("runtime_sessions")
