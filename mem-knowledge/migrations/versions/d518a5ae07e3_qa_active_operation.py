"""同库批量导入与模型切换共享一个活动名额。"""

import sqlalchemy as sa
from alembic import op

revision = "d518a5ae07e3"
down_revision = "ec65b29a104e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 先建立新的保护再移除旧索引，遇到存量冲突由事务回退，不强制终止已有任务。
    op.create_index(
        "uq_qa_active_operation",
        "qa_jobs",
        ["kb_id"],
        unique=True,
        postgresql_where=sa.text(
            "kind IN ('import','rebuild') AND status IN ('pending','running')"
        ),
    )
    op.drop_index("uq_qa_import", table_name="qa_jobs")


def downgrade() -> None:
    op.create_index(
        "uq_qa_import",
        "qa_jobs",
        ["kb_id"],
        unique=True,
        postgresql_where=sa.text("kind='import' AND status IN ('pending','running')"),
    )
    op.drop_index("uq_qa_active_operation", table_name="qa_jobs")
