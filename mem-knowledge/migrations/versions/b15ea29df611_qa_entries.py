"""独立问答库的条目、索引配置与可恢复任务。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b15ea29df611"
down_revision = "9b3ac7e52d61"
branch_labels = None
depends_on = None

OLD_SOURCE = (
    "type IS NOT NULL AND ((type = 'Folder' AND source IS NULL) OR "
    "(source IS NOT NULL AND ((type = 'General' AND source = 'space') OR "
    "(type = 'Web' AND source = 'website') OR "
    "(type = 'Third-party' AND source = 'third_party'))))"
)


OLD_STRATEGY = (
    "type IS NOT NULL AND ((type = 'Folder' AND index_strategy IS NULL) OR "
    "(type <> 'Folder' AND index_strategy IS NOT NULL "
    "AND index_strategy IN ('rag', 'wiki', 'rag_wiki')))"
)

SOURCE_TYPE_CHECK = (
    "type IS NOT NULL AND ((type = 'Folder' AND source IS NULL) OR "
    "(source IS NOT NULL AND ((type IN ('General', 'QA') AND source = 'space') OR "
    "(type = 'Web' AND source = 'website') OR "
    "(type = 'Third-party' AND source = 'third_party'))))"
)
INDEX_STRATEGY_CHECK = (
    "type IS NOT NULL AND ((type = 'Folder' AND index_strategy IS NULL) OR "
    "(type = 'QA' AND index_strategy IS NOT NULL AND index_strategy = 'qa') OR "
    "(type NOT IN ('Folder','QA') AND index_strategy IS NOT NULL "
    "AND index_strategy IN ('rag', 'wiki', 'rag_wiki')))"
)


def _constraints(source, strategy):
    for name, condition in (
        ("ck_knowledges_source_type", source),
        ("ck_knowledges_index_strategy", strategy),
    ):
        op.drop_constraint(name, "knowledges", type_="check")
        op.create_check_constraint(name, "knowledges", condition)


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "qa_settings",
        sa.Column("kb_id", sa.UUID(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("generation", sa.Uuid(), nullable=False),
        sa.Column("index_mode", sa.String(length=24), nullable=False),
        sa.Column("question_index_mode", sa.String(length=16), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("rebuild_id", sa.Uuid(), nullable=True),
        sa.CheckConstraint(
            "index_mode IN ('question_only','question_answer') AND "
            "question_index_mode IN ('combined','separate')",
            name="ck_qa_modes",
        ),
        sa.CheckConstraint("version > 0", name="ck_qa_version"),
        sa.ForeignKeyConstraint(
            ["kb_id"],
            ["knowledges.id"],
        ),
        sa.PrimaryKeyConstraint("kb_id"),
    )
    op.create_table(
        "qa_entries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kb_id", sa.UUID(), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("question_key", sa.Text(), nullable=False),
        sa.Column("standard_question", sa.String(length=200), nullable=False),
        sa.Column("standard_answer", sa.Text(), nullable=False),
        sa.Column("similar_questions", postgresql.JSONB(), nullable=False),
        sa.Column("negative_questions", postgresql.JSONB(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), nullable=False),
        sa.Column("index_status", sa.String(length=16), nullable=False),
        sa.Column("index_error", sa.Text(), nullable=True),
        sa.Column("row_version", sa.BigInteger(), nullable=False),
        sa.Column("content_revision", sa.BigInteger(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("updated_by", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            "index_status IN ('pending','indexing','ready','failed','disabled')",
            name="ck_qa_index_status",
        ),
        sa.CheckConstraint("row_version > 0 AND content_revision > 0", name="ck_qa_revisions"),
        sa.ForeignKeyConstraint(["kb_id"], ["qa_settings.kb_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_qa_list",
        "qa_entries",
        ["kb_id", "dataset_id", "updated_at", "id"],
        unique=False,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index(
        "uq_qa_question",
        "qa_entries",
        ["kb_id", "dataset_id", "question_key"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_table(
        "qa_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kb_id", sa.UUID(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("args", postgresql.JSONB(), nullable=False),
        sa.Column("progress", postgresql.JSONB(), nullable=False),
        sa.Column("request_key", sa.Uuid(), nullable=True),
        sa.Column("lease_token", sa.Uuid(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('preview','import','index','rebuild','cleanup')", name="ck_qa_job_kind"
        ),
        sa.CheckConstraint(
            "status IN ('pending','running','succeeded','partially_succeeded','failed')",
            name="ck_qa_job_status",
        ),
        sa.ForeignKeyConstraint(["kb_id"], ["qa_settings.kb_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_qa_due",
        "qa_jobs",
        ["next_at"],
        unique=False,
        postgresql_where=sa.text("next_at IS NOT NULL"),
    )
    op.create_index("ix_qa_jobs_kb", "qa_jobs", ["kb_id", "kind"], unique=False)
    op.create_index(
        "uq_qa_import",
        "qa_jobs",
        ["kb_id"],
        unique=True,
        postgresql_where=sa.text("kind='import' AND status IN ('pending','running')"),
    )
    op.create_index(
        "uq_qa_request",
        "qa_jobs",
        ["kb_id", "actor_id", "request_key"],
        unique=True,
        postgresql_where=sa.text("request_key IS NOT NULL"),
    )
    _constraints(SOURCE_TYPE_CHECK, INDEX_STRATEGY_CHECK)


def downgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    # 先收回类型约束，存在问答库时 PG 会拒绝本次回退，保留整个数据集。
    _constraints(OLD_SOURCE, OLD_STRATEGY)
    op.drop_table("qa_jobs")
    op.drop_table("qa_entries")
    op.drop_table("qa_settings")
