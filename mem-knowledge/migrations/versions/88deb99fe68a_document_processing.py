"""track document processing runs and stages

Revision ID: 88deb99fe68a
Revises: d518a5ae07e3
"""

from alembic import op
import sqlalchemy as sa


revision = "88deb99fe68a"
down_revision = "d518a5ae07e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_processing_runs",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.UUID(), nullable=False),
        sa.Column("kb_id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("source_batch_id", sa.String(length=128), nullable=False),
        sa.Column("run_seq", sa.Integer(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("document_status", sa.String(length=24), nullable=False),
        sa.Column("task_status", sa.String(length=24), nullable=False),
        sa.Column("current_stage", sa.String(length=24), nullable=True),
        sa.Column("status_detail", sa.String(length=32), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("queued_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("ingest_finished_at", sa.DateTime(), nullable=True),
        sa.Column("error_code", sa.String(length=80), nullable=True),
        sa.Column("wiki_version", sa.BigInteger(), nullable=True),
        sa.Column("trace_id", sa.String(length=32), nullable=True),
        sa.Column("parent_span_id", sa.String(length=16), nullable=True),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("run_id"),
        sa.UniqueConstraint("document_id", "run_seq", name="uq_doc_run_seq"),
        sa.UniqueConstraint("document_id", "source_batch_id", name="uq_doc_run_batch"),
    )
    op.create_table(
        "document_processing_stages",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("stage_code", sa.String(length=24), nullable=False),
        sa.Column("parent_stage_code", sa.String(length=24), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("error_code", sa.String(length=80), nullable=True),
        sa.ForeignKeyConstraint(
            ["run_id"], ["document_processing_runs.run_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("run_id", "stage_code"),
    )


def downgrade() -> None:
    op.drop_table("document_processing_stages")
    op.drop_table("document_processing_runs")
