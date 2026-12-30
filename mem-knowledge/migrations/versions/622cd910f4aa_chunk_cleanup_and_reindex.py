"""持久记录文档的异步清理、图谱来源与嵌入模型重建进度。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "622cd910f4aa"
down_revision = "e42bc0a92892"
branch_labels = None
depends_on = None


def _lease():
    return (
        sa.Column("lease_token", UUID(as_uuid=True)),
        sa.Column("lease_expires_at", sa.DateTime),
        sa.Column("next_at", sa.DateTime),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("error_type", sa.String(128)),
        sa.Column("updated_at", sa.DateTime, nullable=False),
    )


def upgrade() -> None:
    op.add_column("knowledges", sa.Column("chunk_index_name", sa.String(255)))
    op.add_column("documents", sa.Column("graph_source_batch_id", sa.String(128)))
    op.add_column("chunks", sa.Column("target_generation", UUID(as_uuid=True)))
    op.add_column("chunks", sa.Column("target_revision", sa.BigInteger))
    op.create_table(
        "chunk_document_cleanups",
        sa.Column("document_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("knowledge_id", UUID(as_uuid=True), nullable=False),
        sa.Column("stage", sa.String(24), nullable=False),
        sa.Column("graph_requested_at", sa.DateTime),
        sa.Column("graph_completed_at", sa.DateTime),
        sa.Column("completed_at", sa.DateTime),
        *_lease(),
    )
    op.create_index(
        "ix_chunk_cleanup_pending",
        "chunk_document_cleanups",
        ["next_at", "document_id"],
        postgresql_where=sa.text("completed_at IS NULL"),
    )
    op.execute("""
        INSERT INTO chunk_document_cleanups(document_id,knowledge_id,stage,updated_at)
        SELECT id,kb_id,'pending',chunks_delete_requested_at FROM documents
        WHERE chunks_delete_requested_at IS NOT NULL
    """)
    op.create_table(
        "chunk_index_builds",
        sa.Column("knowledge_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("generation", UUID(as_uuid=True), nullable=False),
        sa.Column("source_embedding_id", UUID(as_uuid=True)),
        sa.Column("target_embedding_id", UUID(as_uuid=True), nullable=False),
        sa.Column("source_index", sa.String(255), nullable=False),
        sa.Column("target_index", sa.String(255), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        *_lease(),
    )
    op.create_index(
        "ix_chunk_build_pending",
        "chunk_index_builds",
        ["next_at", "knowledge_id"],
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    # 已切换过物理索引时，旧版本只认识默认名。改回默认读写目标并确认无待办再降级。
    if not op.get_context().as_sql:
        busy = op.get_bind().scalar(
            sa.text("""
            SELECT EXISTS(SELECT 1 FROM knowledges WHERE chunk_index_name IS NOT NULL)
                OR EXISTS(SELECT 1 FROM chunk_document_cleanups WHERE completed_at IS NULL)
                OR EXISTS(SELECT 1 FROM chunk_index_builds WHERE status = 'pending')
        """)
        )
        if busy:
            raise RuntimeError("先恢复原索引并完成文档清理和重建任务，再降级")
    op.drop_table("chunk_index_builds")
    op.drop_table("chunk_document_cleanups")
    op.drop_column("chunks", "target_revision")
    op.drop_column("chunks", "target_generation")
    op.drop_column("documents", "graph_source_batch_id")
    op.drop_column("knowledges", "chunk_index_name")
