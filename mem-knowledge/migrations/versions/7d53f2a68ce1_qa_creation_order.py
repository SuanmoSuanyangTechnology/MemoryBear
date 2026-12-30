"""按创建时间和条目 ID 顺序读取问答列表和导出数据。"""

import sqlalchemy as sa
from alembic import op

revision = "7d53f2a68ce1"
down_revision = "d518a5ae07e3"
branch_labels = None
depends_on = None


def _replace_index(old_name: str, new_name: str, timestamp: str) -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # 先建后删，避免在建索引期间持有删除旧索引所需的排他锁。
    op.create_index(
        new_name,
        "qa_entries",
        ["kb_id", "dataset_id", timestamp, "id"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.drop_index(old_name, table_name="qa_entries")


def upgrade() -> None:
    _replace_index("ix_qa_list", "ix_qa_list_created", "created_at")


def downgrade() -> None:
    _replace_index("ix_qa_list_created", "ix_qa_list", "updated_at")
