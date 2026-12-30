"""202612291816

Revision ID: 6bdda6bafb42
Revises: d4b8f1a6c2e9
Create Date: 2026-12-29 18:16:30.399473

"""
import logging
from collections import defaultdict
from uuid import UUID

import sqlalchemy as sa
from alembic import op
from redbear_model.bindings import application, identity, knowledge, memory
from redbear_model.bindings.contracts import Query
from redbear_model.bindings.source import Source

revision = '6bdda6bafb42'
down_revision = 'd4b8f1a6c2e9'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 并发建索引单独提交。后续回填失败重试时只复用已建好的有效索引。
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_usage_unsettled_tenant",
            "model_usage_records",
            ["tenant_id"],
            postgresql_where=sa.text(
                "metering_state IN ('pending', 'ready', 'review') "
                "AND metering_detail ->> 'settled_at' IS NULL"
            ),
            postgresql_concurrently=True,
            if_not_exists=True,
        )
    valid_index = sa.text("""
        SELECT indisvalid FROM pg_index
        WHERE indexrelid = 'ix_usage_unsettled_tenant'::regclass
          AND indrelid = 'model_usage_records'::regclass
    """)
    if not op.get_bind().scalar(valid_index):
        raise RuntimeError("未结算用量索引无效，请先核对并发建索引结果")
    _backfill()


def _backfill() -> None:
    # 缺失配置没有可锁的行。锁定来源与目标，防止核对后插入同名配置或第二条渠道。
    op.execute("LOCK TABLE model_bases IN SHARE MODE")
    op.execute("LOCK TABLE model_channels, model_configs IN SHARE ROW EXCLUSIVE MODE")
    statement = sa.text("""
        WITH members AS (
            SELECT g.tenant_id, g.is_active, g.is_public,
                   CASE WHEN g.type = 'chat' THEN 'llm' ELSE g.type END AS family,
                   item->>'provider' AS provider, item->>'model_name' AS name
            FROM model_configs g
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE WHEN jsonb_typeof(g.config::jsonb->'members') = 'array'
                     THEN g.config::jsonb->'members' END
            ) item
            WHERE g.provider = 'composite' AND g.custom_removed_at IS NULL
              AND item->>'model_config_id' IS NULL
              AND item->>'provider' IN ('gpustack', 'dashscope')
              AND jsonb_typeof(item->'model_name') = 'string'
        ), missing AS (
            SELECT tenant_id, provider, min(name) AS name, min(family) AS family
            FROM members m
            WHERE NOT EXISTS (
                SELECT FROM model_configs x
                WHERE x.tenant_id = m.tenant_id AND x.provider = m.provider
                  AND lower(btrim(x.name)) = lower(btrim(m.name))
            )
            GROUP BY tenant_id, provider, lower(btrim(name))
            HAVING bool_or(is_active) AND NOT bool_or(is_public)
               AND count(DISTINCT name) = 1 AND count(DISTINCT family) = 1
               AND min(family) IN ('llm', 'embedding', 'rerank')
               AND min(name) !~ '^[[:space:]]|[[:space:]]$' AND length(min(name)) BETWEEN 1 AND 255
        ), owners AS (
            SELECT m.*, (array_agg(c.id))[1] AS channel_id
            FROM missing m
            JOIN model_channels c ON c.tenant_id = m.tenant_id AND c.provider = m.provider
              -- 停用的匹配渠道也参与计数，避免恢复后丢失原备用渠道。
              AND c.source = 'manual' AND jsonb_typeof(c.model_names) = 'array'
              AND (c.model_names = '[]'::jsonb OR c.model_names ? m.name)
            WHERE NOT EXISTS (
                SELECT FROM model_bases b
                WHERE b.provider = m.provider AND b.name = m.name AND b.is_deprecated
            )
            GROUP BY m.tenant_id, m.provider, m.name, m.family
            HAVING count(*) = 1 AND bool_and(c.is_active AND c.protocol IS NULL
                AND btrim(c.credential_encrypted) <> '' AND jsonb_typeof(c.extra) = 'object'
                AND NOT c.extra ? 'revoked' AND NOT c.extra ? 'ea729f3b6c81')
        ), added AS (
            INSERT INTO model_configs (
                id, tenant_id, channel_id, provider, name, display_name, type,
                is_legacy_channel, is_active, is_public, is_composite, config,
                input_modalities, output_modalities, features, capability, is_omni,
                load_balance_strategy, created_at, updated_at
            )
            SELECT gen_random_uuid(), tenant_id, channel_id, provider, name, name, family,
                   true, true, false, false, '{}', '{text}',
                   CASE WHEN family = 'llm' THEN '{text}' ELSE '{}' END::varchar[],
                   '{}', '{}', false, 'none', now() AT TIME ZONE 'UTC', now() AT TIME ZONE 'UTC'
            FROM owners
            RETURNING *
        ), saved AS (
            -- 每个渠道只推进一次版本，保留原时间及本次插入行的校验值供回退核对。
            SELECT c.id, jsonb_object_agg(a.id::text, md5(to_jsonb(a)::text)) AS models,
                   greatest(now() AT TIME ZONE 'UTC', c.updated_at + interval '1 microsecond') AS version
            FROM added a JOIN model_channels c ON c.id = a.channel_id
            GROUP BY c.id
        ), marked AS (
            UPDATE model_channels c
            SET extra = c.extra || jsonb_build_object('ea729f3b6c81', jsonb_build_object(
                    'models', s.models, 'previous', c.updated_at, 'version', s.version)),
                updated_at = s.version
            FROM saved s WHERE c.id = s.id
            RETURNING c.id
        )
        SELECT (SELECT count(*) FROM missing), (SELECT count(*) FROM added), count(*) FROM marked
    """)
    result = op.get_bind().execute(statement).one()
    logging.getLogger(__name__).info("历史分组缺失配置候选 %d，补建 %d，涉及手动渠道 %d", *result)


def _backfilled_ids() -> dict[UUID, list[UUID]]:
    statement = sa.text("""
        SELECT c.tenant_id, a.key::uuid AS id,
               c.updated_at = (c.extra->'ea729f3b6c81'->>'version')::timestamp
               AND md5(to_jsonb(m)::text) = a.value AS unchanged
        FROM model_channels c
        CROSS JOIN LATERAL jsonb_each_text(c.extra->'ea729f3b6c81'->'models') a
        LEFT JOIN model_configs m ON m.id = a.key::uuid AND m.tenant_id = c.tenant_id
            AND m.channel_id = c.id AND m.is_legacy_channel
        ORDER BY c.tenant_id, a.key
    """)
    ids = defaultdict(list)
    for tenant, model_id, unchanged in op.get_bind().execute(statement):
        if not unchanged:
            raise RuntimeError(f"补建模型 {model_id} 或所属渠道已变化，停止回退")
        ids[tenant].append(model_id)
    return ids


def _reference_data(conn, owner: str, reader, query: Query):
    src = Source(conn, owner, query)
    reader(src)
    if src.data.invalid:
        raise RuntimeError(f"{owner} 引用数据无法解析，停止回退")
    return src.data


def _has_references(conn, tenant: UUID, ids: list[UUID]) -> bool:
    query = Query(tenant_id=tenant, model_ids=ids)
    data = _reference_data(conn, "identity", identity.read, query)
    if data.bindings:
        return True
    spaces = list(data.workspace_ids)
    if spaces:
        scoped = Query(tenant_id=tenant, model_ids=ids, workspace_ids=spaces)
        for owner, reader in (("application", application.read), ("knowledge", knowledge.read)):
            if _reference_data(conn, owner, reader, scoped).bindings:
                return True
        scopes = identity.resolve_local(conn, spaces, tenant)
        memory_src = Source(conn, "memory", scoped)
        memory.read(memory_src, scopes)
        if memory_src.data.invalid or memory_src.data.bindings:
            return True

    impact = Query(tenant_id=tenant, model_ids=ids, impact=True)
    impact_data = _reference_data(conn, "identity", identity.read, impact)
    if impact_data.impacts:
        return True
    impact_spaces = list(impact_data.workspace_ids)
    if impact_spaces:
        scoped_impact = Query(
            tenant_id=tenant, model_ids=ids, workspace_ids=impact_spaces, impact=True
        )
        for owner, reader in (("application", application.read), ("knowledge", knowledge.read)):
            if _reference_data(conn, owner, reader, scoped_impact).impacts:
                return True
    return False


def _undo_backfill() -> None:
    tenants = _backfilled_ids()
    if not tenants:
        return
    # 引用检查直接读同库的引用表（model-service 与 identity / application /
    # knowledge / memory 共用 DB_NAME），不在迁移事务内发远程请求，避免
    # 「事务内远程调用」以及依赖外部服务在线才能降级。
    conn = op.get_bind()
    for tenant, ids in tenants.items():
        if _has_references(conn, tenant, ids):
            raise RuntimeError(f"租户 {tenant} 的补建模型已有业务引用，停止回退")

    op.execute("LOCK TABLE model_channels, model_configs IN SHARE ROW EXCLUSIVE MODE")
    op.execute("LOCK TABLE model_usage_records IN SHARE MODE")
    if _backfilled_ids() != tenants:
        raise RuntimeError("补建模型清单已变化，停止回退")
    db = op.get_bind()
    ids = [mid for batch in tenants.values() for mid in batch]
    in_use = sa.text("""
        SELECT EXISTS (
            SELECT FROM model_configs g
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE WHEN jsonb_typeof(g.config::jsonb->'members') = 'array'
                     THEN g.config::jsonb->'members' END
            ) item
            WHERE g.provider = 'composite' AND g.custom_removed_at IS NULL
              AND g.tenant_id = ANY(:tenants) AND (item->>'model_config_id')::uuid = ANY(:ids)
        ) OR EXISTS (SELECT FROM model_usage_records WHERE config_id = ANY(:ids))
    """)
    if db.scalar(in_use, {"ids": ids, "tenants": list(tenants)}):
        raise RuntimeError("补建模型已有分组绑定或调用记录，停止回退")
    db.execute(sa.text("DELETE FROM model_configs WHERE id = ANY(:ids)"), {"ids": ids})
    op.execute("""
        UPDATE model_channels
        SET updated_at = (extra->'ea729f3b6c81'->>'previous')::timestamp,
            extra = extra - 'ea729f3b6c81'
        WHERE extra->'ea729f3b6c81'->'models' IS NOT NULL
    """)


def downgrade() -> None:
    _undo_backfill()
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_usage_unsettled_tenant",
            table_name="model_usage_records",
            postgresql_concurrently=True,
            if_exists=True,
        )
