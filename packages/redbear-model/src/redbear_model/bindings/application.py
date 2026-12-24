"""应用服务按运行时选择器收集草稿、完整发布版和标注的引用。"""

import json
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from . import client
from .contracts import Apps, AppSpaces
from .source import Source

# 仅取实际参与选择的字段。不同应用配置表分别批量读取，写入时只查询变更来源。
_CONFIGS = {
    "agent_configs": (
        "a.type='agent'",
        "a.type",
        "r.default_model_config_id",
        (
            "jsonb_build_object('tools',r.tools,'model_parameters',r.model_parameters,"
            "'knowledge_retrieval',r.knowledge_retrieval)"
        ),
    ),
    "multi_agent_configs": (
        "a.type='multi_agent'",
        "a.type",
        "r.default_model_config_id",
        (
            "jsonb_build_object('supervisor_config',r.supervisor_config,'model_parameters',r.model_parameters,"
            "'orchestration_mode',r.orchestration_mode,'sub_agents',r.sub_agents)"
        ),
    ),
    "workflow_configs": (
        "a.type IN ('workflow','pure_workflow')",
        "a.type",
        "NULL",
        "jsonb_build_object('nodes',r.nodes)",
    ),
    "app_releases": ("r.is_active", "r.type", "r.default_model_config_id", "r.config"),
    "app_annotation_settings": ("true", "a.type", "r.model_config_id", "NULL"),
}


def read(src: Source) -> None:
    if src.query.impact:
        _impact(src)
        return
    for source, (condition, kind, default, config) in _CONFIGS.items():
        if src.changed not in (None, "apps", source):
            continue
        for row in src.rows(
            f"""
            SELECT a.workspace_id, a.id app_id, a.name, r.id, {kind} AS type, {default} AS model,
                   {config} AS cfg, {"r.version" if source == "app_releases" else "NULL"} AS version
            FROM apps a JOIN {source} r ON r.app_id=a.id
            WHERE a.is_active AND a.workspace_id = ANY(:spaces) AND {condition}
        """,
            "a.id" if src.changed == "apps" else "r.id",
        ):
            _config(src, source, row)


def _config(src: Source, source: str, row: Any) -> None:
    prefix = f"release:{row.id}:" if source == "app_releases" else f"draft:{row.app_id}:"
    if source == "app_annotation_settings":
        src.add(
            row.model,
            source,
            row.id,
            row.workspace_id,
            "model_config_id",
            "embedding",
            f"annotation:{row.app_id}:model",
            label=row.name,
        )
        return
    cfg = json.loads(row.cfg) if isinstance(row.cfg, str) else row.cfg or {}
    if not isinstance(cfg, dict):
        src.data.invalid.append(prefix + "config")
        return

    def add(
        value: object, slot: str, location: str, params: dict | None = None, kind: str = "llm"
    ) -> None:
        src.add(
            value,
            source,
            row.id,
            row.workspace_id,
            slot,
            kind,
            prefix + location,
            params=params,
            label=row.name,
            version=row.version,
        )

    params = cfg
    if row.type == "multi_agent":
        params = {**cfg, **(cfg.get("supervisor_config") or {})}
    add(row.model, "default_model_config_id", "model", params)
    if row.type in ("agent", "multi_agent"):
        add(
            (params.get("knowledge_retrieval") or {}).get("reranker_id"),
            "knowledge_retrieval.reranker_id",
            "reranker",
            kind="rerank",
        )
    if row.type not in ("workflow", "pure_workflow"):
        return
    nodes = cfg.get("nodes")
    if nodes is not None and not isinstance(nodes, list):
        src.data.invalid.append(prefix + "nodes")
        return
    for i, node in enumerate(nodes or []):
        loc, slot = f"nodes.{i}.", f"nodes.{i + 1}."
        if not isinstance(node, dict):
            src.data.invalid.append(prefix + loc + "node")
            continue
        kind, opts = node.get("type"), node.get("config") or {}
        if not isinstance(opts, dict) or not isinstance(kind, str):
            src.data.invalid.append(prefix + loc + "config")
            continue
        if kind in ("llm", "question-classifier", "parameter-extractor"):
            add(opts.get("model_id"), slot + "model_id", loc + "model_id", opts)
        elif kind == "agent" and opts.get("mode") != "reference":
            model, retrieval = opts.get("model") or {}, opts.get("knowledge_retrieval") or {}
            if not isinstance(model, dict) or not isinstance(retrieval, dict):
                src.data.invalid.append(prefix + loc + "agent")
                continue
            add(
                model.get("model_id"),
                slot + "model.model_id",
                loc + "model.model_id",
                {**opts, **(model.get("completion_params") or {})},
            )
            add(
                retrieval.get("reranker_id") or opts.get("reranker_id"),
                slot + "reranker_id",
                loc + "reranker_id",
                kind="rerank",
            )
        elif kind == "knowledge-retrieval":
            add(opts.get("reranker_id"), slot + "reranker_id", loc + "reranker_id", kind="rerank")
            if opts.get("metadata_filter_mode") == "auto":
                model = opts.get("metadata_model")
                if not isinstance(model, dict):
                    src.data.invalid.append(prefix + loc + "metadata_model")
                    continue
                add(
                    model.get("model_id"),
                    slot + "metadata_model.model_id",
                    loc + "metadata_model",
                    model.get("completion_params"),
                )


def config_model_refs(config: Any) -> set[str]:
    """旧发布影响面沿用冻结配置中的全部模型键。"""
    found: set[str] = set()
    if isinstance(config, dict):
        for key, value in config.items():
            if key in ("model_id", "reranker_id") and isinstance(value, str) and value:
                found.add(value)
            else:
                found.update(config_model_refs(value))
    elif isinstance(config, list):
        for item in config:
            found.update(config_model_refs(item))
    return found


def app_spaces(db: Session, body: Apps) -> AppSpaces:
    """应用与空间分别由本服务和身份服务核实，未命中要显式返回空值。"""
    rows = db.execute(
        text("SELECT id, workspace_id FROM apps WHERE id=ANY(:ids) AND is_active"),
        {"ids": body.app_ids},
    )
    apps = {row.id: row.workspace_id for row in rows}
    spaces = list(set(apps.values()))
    scopes = client.workspace_scopes(spaces) if spaces else {}
    matches = dict.fromkeys(body.app_ids)
    for app_id, wid in apps.items():
        scope = scopes[wid]
        if scope is not None and scope.active and scope.tenant_id == body.tenant_id:
            matches[app_id] = wid
    return AppSpaces(tenant_id=body.tenant_id, workspaces=matches)


def platform_app_names(db: Session, model_id: UUID) -> list[str]:
    """平台管理面删除公共模型前，沿用跨租户的三类默认模型引用口径。"""
    return list(
        db.scalars(
            text("""
        SELECT DISTINCT a.name FROM apps a JOIN (
            SELECT app_id FROM agent_configs WHERE default_model_config_id=:mid
            UNION ALL SELECT app_id FROM multi_agent_configs WHERE default_model_config_id=:mid
            UNION ALL SELECT app_id FROM app_releases WHERE default_model_config_id=:mid
        ) refs ON refs.app_id=a.id
        WHERE a.name IS NOT NULL AND a.name <> '' ORDER BY a.name
    """),
            {"mid": model_id},
        )
    )


def _impact(src: Source) -> None:
    wanted = {str(i) for i in src.wanted or ()}
    for row in src.rows("""
        SELECT a.name,r.id,r.version_name,r.default_model_config_id,r.config FROM apps a
        JOIN app_releases r ON a.current_release_id=r.id AND r.app_id=a.id
        WHERE (:public OR a.workspace_id=ANY(:spaces)) AND a.is_active AND a.status='active'
        ORDER BY a.name,r.version
    """):
        info = {"name": row.name, "id": str(row.id), "detail": f"发布版本 {row.version_name}"}
        if str(row.default_model_config_id) in wanted:
            src.data.impacts.append(
                {**info, "type": "app_release", "config_id": str(row.default_model_config_id)}
            )
        for mid in sorted(config_model_refs(row.config) & wanted):
            src.data.impacts.append(
                {
                    **info,
                    "type": "app_release_config",
                    "config_id": mid,
                    "detail": info["detail"] + " 冻结配置",
                }
            )
