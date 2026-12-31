"""补齐旧看板和 Trace 分支未执行的问答索引与分块字段迁移。

旧链从 d518a5ae07e3 直达 e7b2d4c9a1f3、88deb99fe68a。调整父版本后，
已在这两个版本上的库不会再执行新接入的前置迁移。只补实际缺失的结构。
"""

import sqlalchemy as sa
from alembic import op

revision = "c243cb2a80f3"
down_revision = "88deb99fe68a"
branch_labels = None
depends_on = None


def _missing_revisions() -> list[str]:
    if op.get_context().as_sql:
        raise RuntimeError("知识库前置迁移需要在线核对索引和字段")

    inspector = sa.inspect(op.get_bind())
    indexes = [
        index
        for index in inspector.get_indexes("qa_entries")
        if index["name"] in {"ix_qa_list", "ix_qa_list_created"}
    ]
    if len(indexes) != 1:
        raise RuntimeError("问答列表索引与已知的迁移基线不一致")
    index = indexes[0]
    old_index = index["name"] == "ix_qa_list"
    timestamp = "updated_at" if old_index else "created_at"
    predicate = index.get("dialect_options", {}).get("postgresql_where", "")
    if (
        index["unique"]
        or index["column_names"] != ["kb_id", "dataset_id", timestamp, "id"]
        or predicate.strip("() ") != "deleted_at IS NULL"
    ):
        raise RuntimeError("问答列表索引定义与已知的迁移基线不一致")

    pending = next(
        (c for c in inspector.get_columns("documents") if c["name"] == "chunk_policy_pending"),
        None,
    )
    if pending and (
        not isinstance(pending["type"], sa.Boolean)
        or not pending["nullable"]
        or pending["default"] is not None
    ):
        raise RuntimeError("文档临时分块标记与已知的迁移基线不一致")

    missing = []
    if old_index:
        missing.append("7d53f2a68ce1")
    if pending is None:
        missing.append("98d320ac6f42")
    return missing


def upgrade() -> None:
    for predecessor in _missing_revisions():
        op.get_context().script.get_revision(predecessor).module.upgrade()


def downgrade() -> None:
    # 规范链上的父版本已依赖两项结构。此处只验证父版本，避免误删已有数据。
    # 继续回退时，分别由 98d320ac6f42 和 7d53f2a68ce1 的 downgrade 还原。
    if _missing_revisions():
        raise RuntimeError("无法回退到缺少前置结构的 Trace 版本")
