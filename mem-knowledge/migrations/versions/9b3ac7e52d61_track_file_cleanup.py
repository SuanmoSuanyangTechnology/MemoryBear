"""文件登记删除和待清理对象键原子提交，独立于文档清理任务。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "9b3ac7e52d61"
down_revision = "ffba8d290c1a"
branch_labels = None
depends_on = None

TABLE = "knowledge_file_cleanups"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("file_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("knowledge_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("storage_keys", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("lease_token", postgresql.UUID(as_uuid=True)),
        sa.Column("lease_expires_at", sa.DateTime()),
        sa.Column("next_at", sa.DateTime()),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_type", sa.String(128)),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_knowledge_file_cleanups_due", TABLE, ["next_at", "lease_expires_at"])


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("LOCK TABLE knowledge_file_cleanups IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM knowledge_file_cleanups) THEN
                RAISE EXCEPTION 'Pending storage cleanup must finish before downgrade';
            END IF;
        END $$;
    """)
    op.drop_table(TABLE)
