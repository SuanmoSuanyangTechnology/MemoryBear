"""app-bound runtime sessions: release/external key/end user binding columns.

Revision ID: 0002_app_binding
Revises: 0001_runtime_sessions
Create Date: 2026-12-10

Pure additive change: existing workbench bindings keep ``target_type=runtime``
with empty ``app_release_id`` / ``external_key``. The unique binding key for
app conversations is ``(tenant, workspace, app, release, external_key)``;
workbench rows (``app_id IS NULL``) never collide because NULLs are distinct.
"""

import sqlalchemy as sa
from alembic import op

revision = "0002_app_binding"
down_revision = "0001_runtime_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "runtime_sessions",
        sa.Column(
            "app_release_id", sa.String(length=36), server_default="", nullable=False
        ),
    )
    op.add_column(
        "runtime_sessions",
        sa.Column("external_key", sa.String(length=64), server_default="", nullable=False),
    )
    op.add_column(
        "runtime_sessions",
        sa.Column("end_user_id", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ux_runtime_sessions_app_binding",
        "runtime_sessions",
        ["tenant_id", "workspace_id", "app_id", "app_release_id", "external_key"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ux_runtime_sessions_app_binding", table_name="runtime_sessions")
    op.drop_column("runtime_sessions", "end_user_id")
    op.drop_column("runtime_sessions", "external_key")
    op.drop_column("runtime_sessions", "app_release_id")
