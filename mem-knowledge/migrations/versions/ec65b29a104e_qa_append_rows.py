"""追加问答保留每行原始记录，表格导入的问题不受手工编辑器长度限制。"""

import sqlalchemy as sa
from alembic import op

revision = "ec65b29a104e"
down_revision = "b15ea29df611"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("uq_qa_question", table_name="qa_entries")
    op.alter_column(
        "qa_entries", "standard_question", existing_type=sa.String(200), type_=sa.Text()
    )


def downgrade() -> None:
    # 回到旧约束前检查所有数据集，禁止静默截短、合并或丢弃问答。
    incompatible = op.get_bind().scalar(
        sa.text(
            """
            SELECT EXISTS (SELECT 1 FROM qa_entries WHERE length(standard_question) > 200)
                OR EXISTS (
                    SELECT 1 FROM qa_entries WHERE deleted_at IS NULL
                    GROUP BY kb_id, dataset_id, question_key HAVING count(*) > 1
                )
            """
        )
    )
    if incompatible:
        raise RuntimeError("存在同问条目或超过 200 字的标准问，请先核对数据再降级")
    op.alter_column(
        "qa_entries", "standard_question", existing_type=sa.Text(), type_=sa.String(200)
    )
    op.create_index(
        "uq_qa_question",
        "qa_entries",
        ["kb_id", "dataset_id", "question_key"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
