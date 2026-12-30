"""区分旧上传的临时分块配置与已确认的分块策略。"""

import sqlalchemy as sa
from alembic import op

revision = "98d320ac6f42"
down_revision = "7d53f2a68ce1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("documents", sa.Column("chunk_policy_pending", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("documents", "chunk_policy_pending")
