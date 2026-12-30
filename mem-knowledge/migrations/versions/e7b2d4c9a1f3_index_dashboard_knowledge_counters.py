"""Dashboard counters index for top-level active knowledges."""

from alembic import op

revision = "e7b2d4c9a1f3"
down_revision = "d518a5ae07e3"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_knowledges_workspace_parent_status_created"


def upgrade() -> None:
    # The knowledge migration runner executes the whole chain inside one
    # external transaction (with an advisory lock), so CREATE INDEX
    # CONCURRENTLY cannot be used here: Alembic treats the connection as an
    # external transaction and autocommit_block() is a no-op, while a separate
    # connection would block on this transaction's snapshot. knowledges is a
    # small metadata table, so a transactional index build is acceptable.
    op.create_index(
        INDEX_NAME,
        "knowledges",
        ["workspace_id", "parent_id", "status", "created_at"],
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="knowledges", if_exists=True)
