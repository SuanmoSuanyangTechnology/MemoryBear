"""模型服务内的分组展开、切换互斥和绑定校验。只访问模型服务自身的表。"""

from collections import defaultdict
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from . import client
from ..contracts import requires_bound_routing
from .contracts import Binding, EmbeddingModels, EmbeddingSelection, Query, References, Validation


def embedding_models(db: Session, body: EmbeddingSelection) -> EmbeddingModels:
    """仅返回切换所需的名称和保护标记，允许读取已停用的原配置。"""
    rows = db.execute(
        text("""
            SELECT m.id, m.name, m.provider, m.channel_id, m.config, b.is_deprecated
            FROM model_configs m LEFT JOIN model_bases b ON b.id=m.model_id
            WHERE m.id=ANY(:ids) AND (m.tenant_id=:tenant OR m.is_public)
        """),
        {"ids": body.model_ids, "tenant": body.tenant_id},
    )
    models = {
        row.id: {
            "name": row.name, "deprecated": bool(row.is_deprecated),
            "protected": requires_bound_routing(row.provider, row.channel_id, row.config),
        }
        for row in rows
    }
    if models.keys() != set(body.model_ids):
        raise client.Rejected("无法确认切换模型归属")
    return EmbeddingModels(tenant_id=body.tenant_id, models=models)


def groups(db: Session, tenant: UUID) -> dict[UUID, list[Binding]]:
    result = defaultdict(list)
    for row in db.execute(
        text("""
        SELECT g.id, g.name, g.type, item->>'model_config_id' AS member, pos
        FROM model_configs g CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(g.config::jsonb->'members')='array'
                 THEN g.config::jsonb->'members' END
        ) WITH ORDINALITY m(item,pos)
        WHERE g.provider='composite' AND g.tenant_id=:tenant AND item->>'model_config_id' IS NOT NULL
    """),
        {"tenant": tenant},
    ):
        result[row.id].append(
            Binding(
                source="model_configs",
                object_id=row.id,
                workspace_id=None,
                slot=f"members.{row.pos}",
                family="llm" if row.type == "chat" else row.type,
                label=row.name,
                model_id=row.member,
            )
        )
    return result


def _aliases(db: Session, tenant: UUID) -> dict[UUID, UUID]:
    rows = db.execute(
        text("""
        SELECT p.key, m.id FROM model_channels c
        CROSS JOIN LATERAL jsonb_each_text(c.extra->'public_bindings') p
        JOIN model_configs m ON m.id::text=p.value AND m.channel_id=c.id
        WHERE c.tenant_id=:tenant AND m.tenant_id=:tenant AND c.source='custom'
    """),
        {"tenant": tenant},
    )
    return {UUID(public): local for public, local in rows}


def _expand(
    bindings: list[Binding], members: dict[UUID, list[Binding]], aliases: dict[UUID, UUID]
) -> list[Binding]:
    result = []
    for item in bindings:
        result.append(item)
        if item.model_id in aliases:
            result.append(item.model_copy(update={"model_id": aliases[item.model_id]}))
        for member in members.get(item.model_id, ()):
            result.append(
                item.model_copy(update={"model_id": member.model_id, "via_group": item.model_id})
            )
    return result


def references(db: Session, query: Query) -> References:
    members = groups(db, query.tenant_id)
    aliases = _aliases(db, query.tenant_id)
    wanted = set(query.model_ids or ())
    targets = wanted | {
        gid for gid, items in members.items() if any(b.model_id in wanted for b in items)
    }
    targets.update(public for public, mid in aliases.items() if mid in wanted)
    data = client.collect(query.model_copy(update={"model_ids": list(targets)}))
    expanded = _expand(data.bindings, members, aliases)
    for items in members.values():
        expanded.extend(items)
    data.bindings = [b for b in expanded if b.model_id in wanted]
    return data


def _cutover(db: Session, tenants: Sequence[UUID]) -> dict[UUID, bool]:
    if not tenants:
        return {}
    if db.scalar(
        text("""
        SELECT EXISTS (SELECT FROM unnest(CAST(:ids AS uuid[])) t
          WHERE NOT pg_try_advisory_xact_lock_shared(hashtextextended('custom-model:' || t, 0)))
    """),
        {"ids": list(tenants)},
    ):
        raise client.Rejected("租户模型切换中")
    states = {}
    for tid, migrated, pending in db.execute(
        text("""
        SELECT tenant_id,migrated,pending FROM custom_model_migrations WHERE tenant_id=ANY(:ids)
    """),
        {"ids": list(tenants)},
    ):
        if pending:
            raise client.Rejected("租户模型切换中")
        states[tid] = migrated
    return states


def _validate_local(db: Session, tenant: UUID, bindings: list[Binding]) -> None:
    if not bindings:
        return
    ids = list({item.model_id for item in bindings})
    db.execute(
        text("""
        SELECT id FROM model_channels WHERE id IN (
            SELECT channel_id FROM model_configs WHERE id=ANY(:ids)
        ) ORDER BY id FOR SHARE NOWAIT
    """),
        {"ids": ids},
    )
    rows = db.execute(
        text("""
        SELECT m.id, m.provider, m.type, m.input_modalities, m.output_modalities, m.features,
               (m.tenant_id=:tenant AND m.custom_removed_at IS NULL AND m.is_active AND NOT m.is_public
               AND base.is_deprecated IS NOT TRUE AND c.tenant_id=:tenant AND c.is_active
               AND c.source='custom' AND c.custom_protocol='openai' AND c.provider=m.provider
               AND COALESCE(NULLIF(c.api_base,''), NULLIF(c.extra->>'verified_api_base','')) IS NOT NULL
               AND c.credential_encrypted <> '' AND c.model_names ? m.name
               AND NOT (c.extra ? 'revoked')) AS available
        FROM model_configs m LEFT JOIN model_channels c ON c.id=m.channel_id
        LEFT JOIN model_bases base ON base.id=m.model_id
        WHERE m.id=ANY(:ids) AND m.channel_id IS NOT NULL ORDER BY m.id FOR SHARE OF m NOWAIT
    """),
        {"ids": ids, "tenant": tenant},
    )
    models = {m.id: m for m in rows}
    for ref in bindings:
        model = models.get(ref.model_id)
        if model is None:
            continue
        if (
            not model.available
            or ref.family not in ("llm", "embedding")
            or ("llm" if model.type == "chat" else model.type) != ref.family
            or (
                model.provider not in ("openai", "xinference", "gpustack", "speedbear")
                and not (
                    ref.family == "llm" and model.provider in ("dashscope", "minimax", "volcano")
                )
            )
            or not {"text", ref.modality}.issubset(model.input_modalities)
            or (ref.family == "llm" and "text" not in model.output_modalities)
            or not set(ref.features).issubset(model.features)
        ):
            raise client.Rejected("自定义模型已变化或不满足绑定条件")


def validate(db: Session, body: Validation) -> None:
    """与维护端竞争时快速拒绝，避免模型库与业务库相互等待。"""
    tenant = body.tenant_id
    if body.public_model_ids is not None:
        public = db.scalars(
            text("""
                SELECT id FROM model_configs WHERE tenant_id=:tenant AND is_public
                AND custom_removed_at IS NULL AND channel_id IS NULL AND id=ANY(:ids)
            """),
            {"tenant": tenant, "ids": body.public_model_ids},
        )
        if set(public) != set(body.public_model_ids):
            raise client.Rejected("无法确认公共模型归属")
    _cutover(db, [tenant])
    refs = list(body.bindings)
    if body.restored:
        for part in client.children(Query(tenant_id=tenant, workspace_ids=body.restored)):
            refs.extend(part.bindings)
    if not refs:
        return
    try:
        pending = {ref.model_id for ref in refs}
        rows = db.execute(
            text("""
            SELECT id,provider,tenant_id,is_active,custom_removed_at,is_public FROM model_configs
            WHERE id=ANY(:ids) ORDER BY id FOR SHARE NOWAIT
        """),
            {"ids": sorted(pending)},
        )
        for row in rows:
            pending.remove(row.id)
            if row.provider == "composite" and (
                (row.tenant_id != tenant and not row.is_public)
                or not row.is_active or row.custom_removed_at is not None
            ):
                raise client.Rejected("模型分组不可用")
        if pending:
            raise client.Rejected("绑定模型不存在或已被删除")
        _validate_local(db, tenant, _expand(refs, groups(db, tenant), _aliases(db, tenant)))
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "55P03":
            raise client.Rejected("模型正在维护，请稍后重试") from exc
        raise


def check_write(
    db: Session, table: str, ids: Sequence[UUID], deleting: bool, retained: dict[str, list[str]]
) -> None:
    if not db.scalar(text("SELECT to_regclass('custom_model_migrations')")):
        return
    if table == "tenant_channels":
        _cutover(db, ids)
        return
    if table == "model_channels":
        sql = """SELECT tenant_id, id, source='manual' AS legacy, false AS composite, is_active
                 FROM model_channels WHERE id=ANY(:ids) AND source <> 'platform'"""
    else:
        sql = """SELECT tenant_id, id,
                 channel_id IS NULL AND NOT is_public AND provider <> 'composite'
                   AND NOT (provider='speedbear' AND (
                     model_id IS NOT NULL OR config->>'upstream_model_id' IS NOT NULL
                   )) AS legacy,
                 provider='composite' AS composite, is_active FROM model_configs WHERE id=ANY(:ids)"""
    rows = db.execute(text(sql), {"ids": list(ids)}).all()
    states = _cutover(db, list({row.tenant_id for row in rows}))
    if deleting:
        return
    changed = defaultdict(dict)
    for row in rows:
        if states.get(row.tenant_id) and row.legacy:
            raise client.Rejected("请通过专用连接维护自备模型")
        if row.composite:
            changed[row.tenant_id][row.id] = row.is_active
    for tenant, group_states in changed.items():
        members = groups(db, tenant)
        local = [m for gid in group_states for m in members.get(gid, ())]
        if not local:
            continue
        used = client.collect(Query(tenant_id=tenant, model_ids=list(group_states)))
        for ref in used.bindings:
            if not group_states[ref.model_id]:
                raise client.Rejected("分组仍被使用")
        refs = local + [b for b in _expand(used.bindings, members, {}) if b.via_group]
        unchanged = {key: set(values) for key, values in retained.items()}
        _validate_local(
            db,
            tenant,
            [
                b
                for b in refs
                if str(b.model_id) not in unchanged.get(str(b.via_group or b.object_id), ())
            ],
        )
