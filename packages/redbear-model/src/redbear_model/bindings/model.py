"""模型服务内的分组展开和公共模型归属核验。只访问模型服务自身的表。"""

from collections import defaultdict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from . import client
from .contracts import (
    Binding,
    ModelCandidate,
    ModelCandidates,
    ModelLookup,
    Query,
    References,
    Validation,
)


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


def validate(db: Session, body: Validation) -> None:
    """仅核实跨租户影响查询所需的公共模型归属。"""
    public = db.scalars(
        text("""
            SELECT id FROM model_configs WHERE tenant_id=:tenant AND is_public
            AND custom_removed_at IS NULL AND channel_id IS NULL AND id=ANY(:ids)
        """),
        {"ids": body.public_model_ids, "tenant": body.tenant_id},
    )
    if set(public) != set(body.public_model_ids):
        raise client.Rejected("无法确认公共模型归属")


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
