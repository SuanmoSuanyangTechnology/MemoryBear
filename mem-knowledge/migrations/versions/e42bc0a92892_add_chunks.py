"""增加逻辑分块、索引租约及文档生产批次状态。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, UUID

revision = "e42bc0a92892"
down_revision = "f2d26ae97b03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column(
            "chunks_initialized", sa.Boolean, nullable=False, server_default=sa.text("false")
        ),
    )
    op.add_column("documents", sa.Column("active_batch_id", sa.String(128)))
    op.add_column("documents", sa.Column("active_batch_mode", sa.String(8)))
    op.add_column("documents", sa.Column("active_batch_sealed_at", sa.DateTime))
    op.add_column(
        "documents",
        sa.Column(
            "active_batch_handoffs",
            ARRAY(sa.Text),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
    )
    op.add_column("documents", sa.Column("last_completed_batch_id", sa.String(128)))
    op.add_column(
        "documents",
        sa.Column(
            "pending_handoffs",
            ARRAY(sa.Text),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
    )
    op.add_column("documents", sa.Column("chunks_handoff_retry_at", sa.DateTime))
    op.add_column("documents", sa.Column("chunks_delete_requested_at", sa.DateTime))
    op.create_index(
        "ix_documents_chunk_handoffs", "documents", ["chunks_handoff_retry_at", "id"],
        postgresql_where=sa.text("cardinality(pending_handoffs) > 0"),
    )
    op.create_index(
        "ix_documents_chunk_deletion", "documents", ["chunks_delete_requested_at", "id"],
        postgresql_where=sa.text("chunks_delete_requested_at IS NOT NULL"),
    )
    op.create_table(
        "chunks",
        sa.Column(
            "document_id",
            UUID(as_uuid=True),
            sa.ForeignKey("documents.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("chunk_id", sa.String(256), primary_key=True),
        sa.Column("knowledge_id", UUID(as_uuid=True), nullable=False),
        sa.Column("sort_id", sa.BigInteger, nullable=False),
        sa.Column("content", sa.JSON, nullable=False),
        sa.Column("status", sa.Integer, nullable=False),
        sa.Column("is_enabled", sa.Boolean, nullable=False),
        sa.Column("chunk_type", sa.String(16)),
        sa.Column("block_type", sa.String(16)),
        sa.Column("parent_id", sa.String(256)),
        sa.Column("source_chunk_id", sa.String(256)),
        sa.Column("batch_id", sa.String(128)),
        sa.Column("question", sa.Text),
        sa.Column("answer", sa.Text),
        sa.Column(
            "asset_file_ids", ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'::text[]")
        ),
        sa.Column("vision_text", sa.Text),
        sa.Column("heading", sa.Text),
        sa.Column("revision", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("indexed_revision", sa.BigInteger),
        sa.Column("index_status", sa.String(16), nullable=False),
        sa.Column("index_attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("next_index_at", sa.DateTime),
        sa.Column("lease_token", UUID(as_uuid=True)),
        sa.Column("lease_expires_at", sa.DateTime),
        sa.Column("index_error", sa.Text),
        sa.Column("index_profile_key", sa.String(64)),
        sa.Column(
            "es_issued_slots",
            ARRAY(sa.Text),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column(
            "counted_in_document", sa.Boolean, nullable=False, server_default=sa.text("false")
        ),
        sa.Column("deleted", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.CheckConstraint("json_typeof(content) = 'string'", name="ck_chunks_content_string"),
        sa.CheckConstraint("cardinality(asset_file_ids) <= 10", name="ck_chunks_asset_limit"),
        sa.CheckConstraint("cardinality(es_issued_slots) <= 13", name="ck_chunks_slot_limit"),
        sa.CheckConstraint(
            "index_status IN ('pending','indexing','done','failed','not_required')",
            name="ck_chunks_index_status",
        ),
    )
    op.create_index(
        "ix_chunks_manage",
        "chunks",
        ["knowledge_id", "document_id", "deleted", "sort_id", "chunk_id"],
    )
    op.create_index(
        "ix_chunks_document_batch", "chunks", ["document_id", "batch_id", "deleted", "index_status"]
    )
    op.create_index(
        "ix_chunks_pending",
        "chunks",
        ["next_index_at", "document_id", "chunk_id"],
        postgresql_where=sa.text("index_status = 'pending'"),
    )
    op.create_index(
        "ix_chunks_expired",
        "chunks",
        ["lease_expires_at", "document_id", "chunk_id"],
        postgresql_where=sa.text("index_status = 'indexing'"),
    )


def downgrade() -> None:
    # 仅用于冻结期或隔离验证。切写后以兼容读回退保留新数据。
    op.drop_table("chunks")
    op.drop_index("ix_documents_chunk_deletion", table_name="documents")
    op.drop_index("ix_documents_chunk_handoffs", table_name="documents")
    for name in (
        "chunks_delete_requested_at",
        "chunks_handoff_retry_at",
        "pending_handoffs",
        "last_completed_batch_id",
        "active_batch_handoffs",
        "active_batch_sealed_at",
        "active_batch_mode",
        "active_batch_id",
        "chunks_initialized",
    ):
        op.drop_column("documents", name)
