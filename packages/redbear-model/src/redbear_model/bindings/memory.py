"""仅在记忆服务中读取记忆设置及重算任务。"""

from uuid import UUID

from .contracts import WorkspaceScope
from .source import Source


def read(src: Source, scopes: dict[UUID, WorkspaceScope] | None = None) -> None:
    if src.changed in (None, "memory_config"):
        for row in src.rows(
            """
            SELECT workspace_id, config_id, llm_id, reflection_model_id, emotion_model_id, embedding_id
            FROM memory_config WHERE workspace_id = ANY(:spaces)
        """,
            "config_id",
        ):
            if src.query.history:
                src.prior(row.embedding_id)
                continue
            for key in ("reflection_model_id", "emotion_model_id"):
                if row[key] != row.llm_id:
                    src.add(
                        row[key],
                        "memory_config",
                        row.config_id,
                        row.workspace_id,
                        key,
                        "llm",
                    )
    if src.changed in (None, "memory_reembed_jobs"):
        for row in src.rows(
            """
            SELECT id, workspace_id, status, old_embedding_config_id, new_embedding_config_id
            FROM memory_reembed_jobs WHERE tenant_id=:tenant AND workspace_id = ANY(:spaces)
        """,
            "id",
        ):
            if src.query.history:
                src.prior(row.old_embedding_config_id, row.new_embedding_config_id)
                continue
            if row.status not in ("pending", "running", "failed"):
                continue
            # 重试只允许当前空间的目标。历史索引证据和仍在执行的任务继续保留。
            if row.status == "failed" and scopes is not None:
                current = scopes[row.workspace_id].embedding
                if current and current != str(row.new_embedding_config_id):
                    continue
            src.add(
                row.new_embedding_config_id,
                "memory_reembed_jobs",
                row.id,
                row.workspace_id,
                "new_embedding_config_id",
                "embedding",
            )
