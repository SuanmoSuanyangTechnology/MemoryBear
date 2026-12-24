"""空间归属、默认预设和可展示范围，由 identity-service 读取。"""

from collections import defaultdict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from .contracts import WorkspaceScope
from .source import Source

SLOTS = ("llm", "embedding", "rerank", "vision", "audio", "video")


def resolve_local(db: Session, ids: list[UUID]) -> dict[UUID, WorkspaceScope]:
    return {
        w.id: WorkspaceScope(tenant_id=w.tenant_id, active=w.is_active is True)
        for w in db.execute(
            text("SELECT id, tenant_id, is_active FROM workspaces WHERE id = ANY(:ids)"),
            {"ids": ids},
        )
    }


def read(src: Source) -> None:
    q, data = src.query, src.data
    preset = (
        src.db.execute(
            text("""
        SELECT id, llm_model_config_id, embedding_model_config_id, rerank_model_config_id,
               vision_model_config_id, audio_model_config_id, video_model_config_id
        FROM workspace_default_model_presets WHERE singleton_key = 'default'
    """)
        )
        .mappings()
        .one_or_none()
    )
    if q.actor_id is not None:
        data.visible = list(
            src.db.scalars(
                text("""
            SELECT w.id FROM workspaces w JOIN users u ON w.tenant_id=u.tenant_id
            WHERE w.tenant_id=:tenant AND w.id=:workspace AND u.id=:actor AND u.is_active
              AND (u.is_superuser OR EXISTS (SELECT FROM workspace_members wm
                  WHERE wm.workspace_id=w.id AND wm.user_id=u.id AND wm.is_active AND wm.role='manager'))
        """),
                {"tenant": q.tenant_id, "actor": q.actor_id, "workspace": q.workspace_id},
            )
        )

    wanted = {str(i) for i in src.wanted or ()}
    if preset is not None and not q.preview and src.changed != "workspaces":
        for slot in SLOTS:
            key = f"{slot}_model_config_id"
            src.add(preset[key], "workspace_default_model_presets", preset.id, None, key, slot, "")
        if q.impact:
            _impact(src, preset, True, wanted)
    if src.changed == "workspace_default_model_presets":
        return
    for w in src.rows(
        """
        SELECT id, name, is_active, is_default_config, memory_config, llm, embedding,
               rerank, vision, audio, video FROM workspaces WHERE (:public OR tenant_id=:tenant)
    """,
        "id",
    ):
        default = w.is_default_config and preset is not None
        if q.history:
            src.prior(w.embedding, preset.embedding_model_config_id if default else None)
            data.workspace_ids.append(w.id)
            continue
        if q.impact:
            _impact(src, w, False, wanted)
            if not q.public:
                data.workspace_ids.append(w.id)
            continue
        if not w.is_active:
            continue
        data.workspace_ids.append(w.id)
        if default and not q.preview:
            continue
        for slot in SLOTS:
            value = preset[f"{slot}_model_config_id"] if default else w[slot]
            src.add(
                value,
                "workspaces",
                w.id,
                w.id,
                slot,
                slot,
                f"workspace:{w.id}:{slot}",
                label=w.name,
                index=[str(w.memory_config) if w.memory_config else None]
                if slot == "embedding"
                else None,
            )


def _impact(src: Source, row: object, preset: bool, wanted: set[str]) -> None:
    slots = defaultdict(list)
    for slot in SLOTS:
        value = row[f"{slot}_model_config_id" if preset else slot]
        if value and str(value) in wanted:
            slots[str(value)].append(slot)
    for mid, names in slots.items():
        src.data.impacts.append(
            {
                "type": "workspace_default_preset" if preset else "workspace",
                "id": str(row.id),
                "name": "工作空间默认预设" if preset else row.name,
                "detail": ("默认预设" if preset else "") + "占用槽位: " + ", ".join(names),
                "config_id": mid,
            }
        )
