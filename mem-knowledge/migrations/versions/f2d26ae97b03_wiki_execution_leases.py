"""记录 Wiki 执行权及重试时间。历史无租约批次交给定向恢复。"""

import sqlalchemy as sa
from alembic import op

revision = "f2d26ae97b03"
down_revision = "b5389f2ea741"
branch_labels = None
depends_on = None

MAP = "wiki_document_states"
REDUCE = "wiki_reduce_deliveries"


def upgrade() -> None:
    for table in (MAP, REDUCE):
        op.add_column(table, sa.Column("lease_until", sa.DateTime()))
        op.add_column(table, sa.Column("next_retry_at", sa.DateTime()))
    op.add_column(
        MAP, sa.Column("worker_loss_count", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column(REDUCE, sa.Column("claimed_revision", sa.BigInteger()))
    op.create_index(
        "ix_wiki_map_lease",
        MAP,
        ["lease_until"],
        postgresql_where=sa.text("lease_until IS NOT NULL"),
    )
    op.create_index(
        "ix_wiki_map_due",
        MAP,
        ["kb_id", "next_retry_at", "updated_at"],
        postgresql_where=sa.text("stage = 'map_pending' AND batch_id IS NULL"),
    )
    op.create_index(
        "ix_wiki_reduce_lease",
        REDUCE,
        ["lease_until"],
        postgresql_where=sa.text("lease_until IS NOT NULL"),
    )
    op.create_index(
        "ix_wiki_reduce_retry",
        REDUCE,
        ["next_retry_at"],
        postgresql_where=sa.text("next_retry_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_wiki_reduce_retry", table_name=REDUCE)
    op.drop_index("ix_wiki_reduce_lease", table_name=REDUCE)
    op.drop_index("ix_wiki_map_due", table_name=MAP)
    op.drop_index("ix_wiki_map_lease", table_name=MAP)
    op.drop_column(REDUCE, "claimed_revision")
    op.drop_column(MAP, "worker_loss_count")
    for table in (REDUCE, MAP):
        op.drop_column(table, "next_retry_at")
        op.drop_column(table, "lease_until")
