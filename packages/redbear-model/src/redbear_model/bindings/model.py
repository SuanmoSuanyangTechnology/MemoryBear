"""模型服务内的分组展开和绑定校验。只访问模型服务自身的表。"""

from collections import defaultdict
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..contracts import requires_bound_routing
from . import client
from .contracts import (
    Binding,
    EmbeddingModels,
    EmbeddingSelection,
    ModelCandidate,
    ModelCandidates,
    ModelLookup,
    Query,
    References,
    Validation,
)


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
    if body.check_projections:
        # 仅原配置原地回填且没有第二条可选渠道时，旧索引可沿用无标记投影。
        # 通用优先与旧点名优先可能选中不同服务，存在歧义时保持隔离。
        unchanged = set(db.scalars(text("""
            SELECT m.id FROM model_configs m
            JOIN model_channels c ON c.tenant_id=m.tenant_id AND c.provider=m.provider
              AND c.source='manual' AND c.is_active
              AND (c.model_names='[]'::jsonb OR c.model_names ? m.name)
            WHERE m.id=ANY(:ids) AND m.tenant_id=:tenant AND m.type='embedding'
              AND m.is_legacy_channel AND m.is_active AND NOT m.is_public
              AND m.custom_removed_at IS NULL
            GROUP BY m.id, m.channel_id
            HAVING count(*)=1 AND bool_and(c.id=m.channel_id AND
                c.extra->'legacy_embedding_origins'->>m.id::text = encode(sha256(convert_to(
                    jsonb_build_array(m.provider,m.name,m.model_id,c.api_base,m.config::jsonb)::text, 'UTF8'
                )), 'hex'))
        """), {"ids": body.model_ids, "tenant": body.tenant_id}))
        for mid, info in models.items():
            info["legacy_projection"] = mid in unchanged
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


def _expand(bindings: list[Binding], members: dict[UUID, list[Binding]]) -> list[Binding]:
    result = []
    for item in bindings:
        result.append(item)
        for member in members.get(item.model_id, ()):
            result.append(
                item.model_copy(update={"model_id": member.model_id, "via_group": item.model_id})
            )
    return result


def references(
    db: Session | None, query: Query, *, members: dict[UUID, list[Binding]] | None = None
) -> References:
    if members is None:
        members = groups(db, query.tenant_id)
    wanted = set(query.model_ids or ())
    targets = wanted | {
        gid for gid, items in members.items() if any(b.model_id in wanted for b in items)
    }
    data = client.collect(query.model_copy(update={"model_ids": list(targets)}))
    expanded = _expand(data.bindings, members)
    for items in members.values():
        expanded.extend(items)
    data.bindings = [b for b in expanded if b.model_id in wanted]
    return data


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
               m.is_legacy_channel,
               (m.tenant_id=:tenant AND m.custom_removed_at IS NULL AND m.is_active AND NOT m.is_public
               AND base.is_deprecated IS NOT TRUE AND c.tenant_id=:tenant AND c.is_active
               AND c.provider=m.provider AND c.credential_encrypted <> ''
               AND NOT (c.extra ? 'revoked')
               AND CASE WHEN m.is_legacy_channel THEN
                   c.source='manual' AND (c.model_names='[]'::jsonb OR c.model_names ? m.name)
               ELSE c.source='custom' AND c.protocol='openai' AND c.model_names ? m.name
                   AND c.api_base <> ''
               END) AS available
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
        if not model.available:
            raise client.Rejected("自定义模型已变化或不满足绑定条件")
        if model.is_legacy_channel:
            continue
        if (
            ref.family not in ("llm", "embedding")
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
            if row.tenant_id != tenant and not row.is_public:
                raise client.Rejected("模型不属于当前租户")
            if row.provider == "composite" and (
                not row.is_active or row.custom_removed_at is not None
            ):
                raise client.Rejected("模型分组不可用")
        if pending:
            raise client.Rejected("绑定模型不存在或已被删除")
        _validate_local(db, tenant, _expand(refs, groups(db, tenant)))
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "55P03":
            raise client.Rejected("模型正在维护，请稍后重试") from exc
        raise


def check_group_write(
    db: Session, ids: Sequence[UUID], retained: dict[str, list[str]]
) -> None:
    """提交前复核本次写入的分组，防止保存期间新增成员已失效。"""
    rows = db.execute(
        text("""
            SELECT tenant_id, id, is_active FROM model_configs
            WHERE id=ANY(:ids) AND provider='composite'
        """),
        {"ids": list(ids)},
    )
    changed = defaultdict(dict)
    for row in rows:
        changed[row.tenant_id][row.id] = row.is_active
    unchanged = {key: set(values) for key, values in retained.items()}
    for tenant, group_states in changed.items():
        members = groups(db, tenant)
        local = [m for gid in group_states for m in members.get(gid, ())]
        if not local:
            continue
        used = client.collect(Query(tenant_id=tenant, model_ids=list(group_states)))
        for ref in used.bindings:
            if not group_states[ref.model_id]:
                raise client.Rejected("分组仍被使用")
        refs = local + [b for b in _expand(used.bindings, members) if b.via_group]
        _validate_local(
            db,
            tenant,
            [
                b
                for b in refs
                if str(b.model_id) not in unchanged.get(str(b.via_group or b.object_id), ())
            ],
        )


def candidates(db: Session, body: ModelLookup) -> ModelCandidates:
    """模型库批量核对渠道、可见性与能力。返回按租户优先、新建优先排列的无凭据元数据。"""
    if body.platform:
        return _platform_candidates(db, body)
    rows = db.execute(
        text("""
            SELECT m.id, m.name, m.provider, m.type,
                   m.channel_id IS NOT NULL AND NOT m.is_legacy_channel AS custom,
                   m.input_modalities, m.output_modalities, m.features
            FROM model_configs m
            LEFT JOIN model_bases b ON b.id=m.model_id
            LEFT JOIN model_channels c ON c.id=m.channel_id
            WHERE (m.id=ANY(:ids) OR m.name=ANY(:names))
              AND (m.tenant_id=:tenant OR m.is_public) AND m.is_active
              AND m.custom_removed_at IS NULL AND b.is_deprecated IS NOT TRUE
              AND (m.channel_id IS NULL OR (
                  m.tenant_id=:tenant AND NOT m.is_public AND m.type<>''
                  AND c.tenant_id=:tenant AND c.provider=m.provider AND c.is_active
                  AND c.credential_encrypted<>'' AND NOT coalesce(c.extra ? 'revoked', false)
                  AND CASE WHEN m.is_legacy_channel THEN
                      c.source='manual' AND (c.model_names='[]'::jsonb OR c.model_names ? m.name)
                  ELSE c.source='custom' AND c.protocol='openai' AND c.model_names ? m.name
                      AND c.api_base<>''
                  END))
            ORDER BY (m.tenant_id=:tenant) DESC NULLS LAST, m.created_at DESC NULLS LAST, m.id DESC
        """), {"ids": body.model_ids, "names": body.names, "tenant": body.tenant_id},
    )
    return ModelCandidates(tenant_id=body.tenant_id, models=[
        ModelCandidate(
            id=r.id, name=r.name, provider=r.provider, type=r.type, custom=r.custom,
            input_modalities=r.input_modalities or [], output_modalities=r.output_modalities or [],
            features=r.features or [],
        ) for r in rows
    ])


def _platform_candidates(db: Session, body: ModelLookup) -> ModelCandidates:
    result = ModelCandidates(tenant_id=body.tenant_id, models=[])
    channels = db.scalars(text("""
        SELECT id FROM model_channels WHERE tenant_id=:tenant AND source='platform'
        AND provider='speedbear' AND is_active AND api_base IS NULL AND NOT (extra ? 'revoked')
        LIMIT 2
    """), {"tenant": body.tenant_id}).all()
    if len(channels) != 1:
        return result
    result.platform_channel_id = channels[0]
    if not body.names:
        return result
    rows = db.execute(text("""
        SELECT m.id, m.name, m.type, m.model_id, m.is_public, m.is_active,
               m.input_modalities, m.output_modalities, m.features, m.capability, m.is_omni,
               b.is_deprecated, b.upstream_catalog_id, m.config->>'upstream_model_id' AS upstream
        FROM model_configs m LEFT JOIN model_bases b ON b.id=m.model_id
        WHERE m.provider='speedbear' AND m.channel_id IS NULL AND m.custom_removed_at IS NULL
          AND m.name=ANY(:names) AND (m.is_public OR (m.tenant_id=:tenant AND m.model_id IS NOT NULL))
        ORDER BY m.is_public DESC
    """), {"names": body.names, "tenant": body.tenant_id})
    by_name = defaultdict(list)
    for row in rows:
        by_name[row.name].append(row)
    for matches in by_name.values():
        member = matches[0]
        if not member.is_active or member.is_deprecated or len(matches) > 2:
            continue
        if len(matches) == 2:
            other = matches[1]
            if member.is_public == other.is_public or not same_family(member.type, other.type):
                continue
            if member.model_id is not None:
                if member.model_id != other.model_id:
                    continue
            elif not member.upstream or member.upstream != str(other.upstream_catalog_id):
                continue
        result.models.append(ModelCandidate(
            id=member.id, name=member.name, provider="speedbear", type=member.type,
            input_modalities=member.input_modalities or [], output_modalities=member.output_modalities or [],
            features=member.features or [], capability=member.capability or [], is_omni=bool(member.is_omni),
        ))
    return result


def same_family(left: str, right: str) -> bool:
    return left == right or (left in ("llm", "chat") and right in ("llm", "chat"))
