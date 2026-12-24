"""保留逻辑分块的全部图片引用，检索单元数量在索引层限制。"""

from alembic import op

revision = "ffba8d290c1a"
down_revision = "622cd910f4aa"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("ck_chunks_asset_limit", "chunks", type_="check")


def downgrade() -> None:
    # PG 会验证存量行。如已存在超过十个引用的分块，拒绝降级并保留原始数据。
    op.create_check_constraint(
        "ck_chunks_asset_limit", "chunks", "cardinality(asset_file_ids) <= 10"
    )
