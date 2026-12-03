"""增加知识库分块存储和搜索索引补偿记录。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "699743c484e1"
down_revision = "b5389f2ea741"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("chunks_initialized", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column("documents", sa.Column("chunk_source_task_id", sa.String(128), nullable=True))
    op.create_table(
        "knowledge_chunks",
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("chunk_id", sa.String(256), nullable=False),
        sa.Column("knowledge_id", sa.Uuid(), nullable=False),
        sa.Column("sort_id", sa.BigInteger(), nullable=False),
        sa.Column("content", postgresql.JSON(), nullable=False),
        sa.Column("meta", postgresql.JSONB(), nullable=False),
        sa.Column("vector", postgresql.JSONB(), nullable=True),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("indexed_revision", sa.BigInteger(), nullable=True),
        sa.Column("deleted", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("document_id", "chunk_id"),
    )
    op.create_index("ix_knowledge_chunks_knowledge_id", "knowledge_chunks", ["knowledge_id"])
    op.create_index(
        "ix_knowledge_chunks_page",
        "knowledge_chunks",
        ["document_id", "deleted", "sort_id", "chunk_id"],
    )
    op.create_table(
        "knowledge_chunk_writes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("payload", postgresql.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_knowledge_chunk_writes_document_id", "knowledge_chunk_writes", ["document_id"]
    )
    op.create_index(
        "ix_knowledge_chunk_writes_recovery", "knowledge_chunk_writes", ["status", "updated_at"]
    )


def downgrade() -> None:
    # 降级前须等待搜索投影补偿完成，旧版本从 ES 读取。
    op.drop_table("knowledge_chunk_writes")
    op.drop_table("knowledge_chunks")
    op.drop_column("documents", "chunk_source_task_id")
    op.drop_column("documents", "chunks_initialized")
