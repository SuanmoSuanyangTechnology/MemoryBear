"""Dashboard counters index for top-level active knowledges."""

from alembic import op

revision = "e7b2d4c9a1f3"
down_revision = "d518a5ae07e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_knowledges_workspace_status_parent_created",
        "knowledges",
        ["workspace_id", "status", "parent_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_knowledges_workspace_status_parent_created", table_name="knowledges"
    )
