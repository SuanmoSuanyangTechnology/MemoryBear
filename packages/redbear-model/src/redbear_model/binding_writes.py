"""在保存模型引用的事务内批量复核。仅接入指定服务的会话，不注册全局事件。"""

from collections import defaultdict
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import inspect
from sqlalchemy.orm import Session

from .bindings import knowledge, model, owners

# 仅收集决定绑定的字段。进度、计数和任务租约变化不需要扫描引用。
_SLOTS = ("llm", "embedding", "rerank", "vision", "audio", "video")
_FIELDS = {
    "workspaces": ("tenant_id", "is_active", "is_default_config", *_SLOTS),
    "workspace_default_model_presets": ("singleton_key", *(f"{s}_model_config_id" for s in _SLOTS)),
    "knowledges": (
        "workspace_id",
        "status",
        "type",
        "permission_id",
        "llm_id",
        "embedding_id",
        "reranker_id",
        "image2text_id",
        "audio2text_id",
        "video2text_id",
    ),
    "documents": ("kb_id", "chunks_delete_requested_at"),
    "document_parser_configs": ("vision_model_id", "audio_model_id", "video_model_id"),
    "chunk_index_builds": ("target_embedding_id", "status"),
    "memory_reembed_jobs": ("new_embedding_config_id", "workspace_id", "tenant_id", "status"),
    "memory_config": ("workspace_id", "llm_id", "reflection_model_id", "emotion_model_id"),
    "apps": ("workspace_id", "type", "is_active", "status", "current_release_id"),
    "app_annotation_settings": ("app_id", "model_config_id"),
    "agent_configs": (
        "app_id",
        "default_model_config_id",
        "knowledge_retrieval",
        "tools",
        "model_parameters",
    ),
    "multi_agent_configs": (
        "app_id",
        "default_model_config_id",
        "supervisor_config",
        "orchestration_mode",
        "sub_agents",
        "model_parameters",
    ),
    "workflow_configs": ("app_id", "nodes"),
    "app_releases": ("app_id", "type", "default_model_config_id", "config", "is_active"),
    # 仅分组声明会新增模型引用。
    "model_configs": (),
}


def check_model_write(
    session: Session,
    table: str,
    ids: Sequence[UUID],
    *,
    deleting: bool = False,
    retained: dict[str, list[str]] | None = None,
    restored: Sequence[UUID] = (),
) -> None:
    """供 ORM 和直接批量 DML 共用。删除在执行前检查，其他写入在执行后、提交前检查。"""
    if not ids or session.get_bind().dialect.name != "postgresql":
        return
    with session.no_autoflush:
        if table == "model_configs":
            if not deleting:
                model.check_group_write(session, ids, retained or {})
        else:
            owners.check_write(session, table, ids, deleting, restored)


def _retained_members(row: Any) -> list[str]:
    """相同分组内调序或删减时，保留声明未变的旧成员。恢复启用时重新检查。"""
    state = inspect(row)
    if any(
        state.attrs[key].history.has_changes()
        for key in ("tenant_id", "provider", "type", "is_public")
    ):
        return []
    if state.attrs.is_active.history.has_changes() and row.is_active:
        return []
    history = state.attrs.config.history
    if history.has_changes() and not history.deleted:
        return []
    current = state.dict.get("config") or {}
    previous = (history.deleted[0] or {}) if history.deleted else current
    old = {
        member["model_config_id"]: member
        for member in previous.get("members") or []
        if isinstance(member, dict) and "model_config_id" in member
    }
    return [
        member["model_config_id"]
        for member in current.get("members") or []
        if isinstance(member, dict) and old.get(member.get("model_config_id")) == member
    ]


class ModelBindingSession(Session):
    """按来源表收集同次 flush 的对象，使用写入所在连接并持锁至事务结束。"""

    def flush(self, objects: Sequence[Any] | None = None) -> None:
        new, dirty, deleted = self.new, self.dirty, self.deleted
        if not (new or dirty or deleted):
            return super().flush(objects)
        # 知识库创建时会单独 flush 父对象，不能提前验证仍未落库的其他行。
        if objects:
            new, dirty, deleted = (rows.intersection(objects) for rows in (new, dirty, deleted))
        writes: dict[str, list[Any]] = defaultdict(list)
        deletes: dict[str, list[UUID]] = defaultdict(list)
        retained: dict[str, list[str]] = {}
        restored: list[UUID] = []
        for row in deleted:
            table = row.__table__.name
            if table in _FIELDS:
                deletes[table].append(inspect(row).identity[0])
        for row in new:
            table = row.__table__.name
            # 新应用、文档的引用由单独的配置行检查。初始记忆的继承值随空间检查，
            # 此时身份服务还无法读取同一事务里新建的空间。
            if table in ("apps", "documents"):
                continue
            if table == "knowledges" and not any(
                getattr(row, field, None) is not None for field in knowledge._SLOTS
            ):
                continue
            if table == "memory_config" and all(
                getattr(row, field, None) in (None, row.llm_id)
                for field in ("reflection_model_id", "emotion_model_id")
            ):
                continue
            # 未赋值时数据库会使用默认供应商 composite，落库后统一复核。
            if table == "model_configs" and row.provider not in (None, "composite"):
                continue
            if table in _FIELDS:
                writes[table].append(row)
        for row in dirty:
            table = row.__table__.name
            if table not in _FIELDS or row in deleted:
                continue
            fields = _FIELDS[table]
            state = inspect(row)
            if fields and not any(
                state.attrs[key].history.has_changes() for key in fields if key in state.attrs
            ):
                continue
            # 失败收尾不新增或恢复引用。即使目标服务故障，也要能记录失败并释放租约。
            if (
                table == "chunk_index_builds"
                and not state.attrs.target_embedding_id.history.has_changes()
                and row.status in ("failed", "knn_failed", "knn_watch_failed")
                and state.attrs.status.history.deleted
                and state.attrs.status.history.deleted[0] in (
                    "pending", "knn_building", "knn_ready", "knn_switching",
                    "knn_watching", "knn_reverting",
                )
            ):
                continue
            if (
                table == "workspaces"
                and state.attrs.is_active.history.has_changes()
                and row.is_active
            ):
                restored.append(state.identity[0])
            if table == "model_configs" and "provider" in state.dict:
                if state.dict["provider"] != "composite":
                    continue
                retained[str(state.identity[0])] = _retained_members(row)
            writes[table].append(row)

        for table, ids in deletes.items():
            check_model_write(self, table, ids, deleting=True)
        super().flush(objects)
        for table, rows in writes.items():
            ids = [inspect(row).identity[0] for row in rows]
            check_model_write(
                self,
                table,
                ids,
                retained=retained if table == "model_configs" else None,
                restored=restored if table == "workspaces" else (),
            )
