"""Dashboard counters index for top-level active knowledges."""

from alembic import op

revision = "e7b2d4c9a1f3"
down_revision = "d518a5ae07e3"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_knowledges_workspace_parent_status_created"


def upgrade() -> None:
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction; it also avoids
    # blocking writes to knowledges while the index is built.
    with op.get_context().autocommit_block():
        op.create_index(
            INDEX_NAME,
            "knowledges",
            ["workspace_id", "parent_id", "status", "created_at"],
            if_not_exists=True,
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            INDEX_NAME,
            table_name="knowledges",
            if_exists=True,
            postgresql_concurrently=True,
        )
