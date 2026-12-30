"""SpeedBear 平台渠道、调用计量和存量自备模型归属。

按原供应商和模型名回填已有的 channel_id，通用渠道优先。回填后只用该渠道，
保留原适配器、渠道、分组和历史用量。降级时恢复本版解除的目录关联和原渠道归属。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB

revision = "34d61a8b129f"
down_revision = "13fc6c67d565"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 先锁表检查旧渠道。发生冲突就报告租户和渠道 ID，禁止自动选一条或清理历史。
    _add_platform_index()
    _add_connections()
    _add_usage()
    _backfill_owners()


def downgrade() -> None:
    # 检查和降级期间不允许并发写入新的连接、配置及计量明细。
    op.execute("LOCK TABLE model_channels, model_configs, model_usage_records IN SHARE MODE")
    if op.get_bind().scalar(
        text("""
        SELECT EXISTS (SELECT FROM model_channels WHERE source='custom')
            OR EXISTS (SELECT FROM model_configs WHERE custom_removed_at IS NOT NULL
                                                OR custom_indexed IS NOT NULL)
    """)
    ):
        raise RuntimeError("仍有自定义渠道或模型归属，请先核对并保留连接数据")
    _drop_usage()
    op.execute("""
        UPDATE model_configs m
        SET model_id = (c.extra->'legacy_catalog_ids'->>m.id::text)::uuid
        FROM model_channels c
        WHERE m.is_legacy_channel AND m.model_id IS NULL
          AND c.id = m.channel_id AND c.tenant_id = m.tenant_id AND c.source = 'manual'
          AND (c.extra->'legacy_catalog_ids') ? m.id::text
    """)
    # 旧版迁移曾写入向量来源指纹，降级时兼容清理。
    op.execute("""
        UPDATE model_channels SET extra = extra - 'legacy_embedding_origins' - 'legacy_catalog_ids'
        WHERE source='manual' AND (extra ? 'legacy_embedding_origins' OR extra ? 'legacy_catalog_ids')
    """)
    op.execute("UPDATE model_configs SET channel_id = NULL WHERE is_legacy_channel")
    _drop_connections()
    _drop_platform_index()


# 一、每个租户最多保留一条平台渠道。停用或已撤销也占位，防止再次开通生成第二条。
_INDEX = "uq_speedbear_platform_tenant"
_PLATFORM = "provider = 'speedbear' AND source = 'platform'"


def _add_platform_index() -> None:
    # 阻止预检与建索引之间插入新冲突，仍允许普通读取。
    op.execute("LOCK TABLE model_channels IN SHARE MODE")
    conflicts = op.get_bind().execute(
        sa.text(f"""
        SELECT tenant_id, array_agg(id ORDER BY id)
        FROM model_channels WHERE {_PLATFORM}
        GROUP BY tenant_id HAVING count(*) > 1 ORDER BY tenant_id
    """)
    )
    report = [f"{tenant}: {', '.join(map(str, ids))}" for tenant, ids in conflicts]
    if report:
        raise RuntimeError("请先核对重复平台渠道及历史关联（租户、渠道 ID）\n" + "\n".join(report))
    op.create_index(
        _INDEX,
        "model_channels",
        ["tenant_id"],
        unique=True,
        postgresql_where=sa.text(_PLATFORM),
    )


def _drop_platform_index() -> None:
    op.drop_index(_INDEX, table_name="model_channels")


# 二、区分使用原供应商适配器的存量绑定和使用兼容协议的新建连接。
def _add_connections() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM model_channels WHERE source = 'custom' LIMIT 1")
    ):
        raise RuntimeError("已有自定义渠道，请先核实协议及连接归属再执行迁移")
    # 普通渠道协议保持空值。只有专用连接才填写协议，原 provider 仍决定密钥解密方式。
    op.add_column("model_channels", sa.Column("custom_protocol", sa.String(32)))
    op.alter_column("model_channels", "source", comment="manual|platform|custom")
    op.alter_column("model_channels", "model_names", comment="覆盖模型集；专用渠道空清单不匹配")
    op.create_check_constraint(
        "ck_channel_custom_protocol",
        "model_channels",
        "(source = 'custom') = (custom_protocol IS NOT NULL)",
    )
    op.add_column("model_configs", sa.Column("custom_removed_at", sa.DateTime()))
    # NULL 表示无法确认是否已建库，改地址前仍需保护已有向量。
    op.add_column("model_configs", sa.Column("custom_indexed", sa.Boolean()))
    # 旧渠道可同时覆盖多个同名配置。专用连接仍按模型名唯一，停用也占位。
    op.add_column(
        "model_configs",
        sa.Column(
            "is_legacy_channel",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
            comment="存量绑定，仅使用所属手动渠道并沿用原供应商适配器",
        ),
    )
    op.create_index(
        "uq_custom_channel_model",
        "model_configs",
        ["tenant_id", "channel_id", sa.text("lower(btrim(name))")],
        unique=True,
        postgresql_where=sa.text(
            "channel_id IS NOT NULL AND NOT is_legacy_channel AND custom_removed_at IS NULL"
        ),
    )


def _drop_connections() -> None:
    op.drop_index("uq_custom_channel_model", table_name="model_configs")
    op.drop_column("model_configs", "is_legacy_channel")
    op.drop_column("model_configs", "custom_indexed")
    op.drop_column("model_configs", "custom_removed_at")
    op.drop_constraint("ck_channel_custom_protocol", "model_channels", type_="check")
    op.drop_column("model_channels", "custom_protocol")
    op.alter_column("model_channels", "source", comment="manual|platform")
    op.alter_column("model_channels", "model_names", comment="覆盖模型集；[]=provider 级默认渠道")


# 三、平台用量与调用终态。保留历史用量，先部署兼容的读取逻辑再启用新计量。
_TABLE = "model_usage_records"
_COLUMNS = {
    "price_version_id": sa.Text(),
    "metering_state": sa.String(20),
    "metering_detail": JSONB(),
    "invocation_id": sa.UUID(),
    "call_status": sa.String(20),
    "call_completed_at": sa.DateTime(),
}


def _add_usage() -> None:
    # 新列对旧记录保持 NULL。调用未结束或供应商未返回实耗时，不能用 0 表示未知。
    for name, kind in _COLUMNS.items():
        op.add_column(_TABLE, sa.Column(name, kind, nullable=True))
    for name in ("input_tokens", "output_tokens"):
        op.alter_column(_TABLE, name, nullable=True)
    # 旧记录不带 invocation_id。新请求先记 pending，最终结果只写在已完成的一次尝试上。
    op.create_check_constraint(
        "ck_usage_state",
        _TABLE,
        """
        (call_status IS NULL) = (call_completed_at IS NULL)
        AND (call_status IS NULL OR (call_status IN ('ok','fallback_succeeded','failed')
             AND metering_state IN ('ready','review'))) IS TRUE
        AND (
          (metering_state IS NULL AND invocation_id IS NULL AND status <> 'pending')
          OR (invocation_id IS NOT NULL
            AND status IN ('pending','ok','fallback_succeeded','failed')
            AND (input_tokens IS NULL OR input_tokens >= 0)
            AND (output_tokens IS NULL OR output_tokens >= 0)
            AND (
            (metering_state = 'not_applicable' AND metering_detail ->> 'source' IN ('platform','probe'))
            OR (metering_state IN ('pending','ready','review')
                AND provider = 'speedbear' AND channel_id IS NOT NULL
                AND metering_detail ->> 'source' = 'platform'
                AND nullif(btrim(price_version_id), '') IS NOT NULL)
          ))
        ) IS TRUE
        AND (metering_state IS NULL OR (metering_state = 'pending') = (status = 'pending'))
        AND (status <> 'pending' OR (input_tokens IS NULL AND output_tokens IS NULL))
    """,
        postgresql_not_valid=True,
    )
    # ready 表示可供账本处理，按不同能力和单位要求完整实耗，缺少证据时只能待核验。
    op.create_check_constraint(
        "ck_usage_ready",
        _TABLE,
        """
        metering_state IS DISTINCT FROM 'ready' OR (
          status IN ('ok','fallback_succeeded') AND (
            (capability = 'llm' AND input_tokens >= 0 AND output_tokens >= 0)
            OR (capability IN ('embedding','rerank') AND input_tokens >= 0 AND output_tokens IS NULL)
            OR (capability = 'tts' AND (
                (metering_detail #>> '{receipt,unit}' = 'input_token'
                 AND input_tokens >= 0 AND output_tokens IS NULL)
                OR (metering_detail #>> '{receipt,unit}' = 'token'
                    AND input_tokens >= 0 AND output_tokens >= 0)
                OR (metering_detail #>> '{receipt,unit}' IN ('character','second')
                    AND input_tokens IS NULL AND output_tokens IS NULL
                    AND jsonb_typeof(metering_detail #> '{receipt,quantity}') = 'number'
                    AND (metering_detail #>> '{receipt,quantity}')::numeric >= 0)
            ))
          )
        ) IS TRUE
    """,
        postgresql_not_valid=True,
    )
    # 保留重试和分批明细，同一次调用只能出现一个最终结果，防止按尝试次数重复计数。
    op.create_index(
        "uq_usage_one_call_result",
        _TABLE,
        ["invocation_id"],
        unique=True,
        postgresql_where=sa.text("invocation_id IS NOT NULL AND call_status IS NOT NULL"),
    )
    op.create_index(
        "ix_usage_ready",
        _TABLE,
        ["id"],
        postgresql_where=sa.text("metering_state = 'ready'"),
    )
    op.create_index(
        "ix_usage_pending",
        _TABLE,
        ["created_at", "id"],
        postgresql_where=sa.text("metering_state = 'pending'"),
    )
    op.execute("ALTER TABLE model_usage_records VALIDATE CONSTRAINT ck_usage_state")
    op.execute("ALTER TABLE model_usage_records VALIDATE CONSTRAINT ck_usage_ready")


def _drop_usage() -> None:
    # 回退代码可保留兼容列，禁止静默删除已经写入的计量依据。
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM model_usage_records WHERE invocation_id IS NOT NULL LIMIT 1")
    ):
        raise RuntimeError("已有平台请求明细，请保留用量列并先核对历史记录")
    for index in ("ix_usage_pending", "ix_usage_ready", "uq_usage_one_call_result"):
        op.drop_index(index, table_name=_TABLE)
    for check in ("ck_usage_ready", "ck_usage_state"):
        op.drop_constraint(check, _TABLE, type_="check")
    for name in ("input_tokens", "output_tokens"):
        op.alter_column(_TABLE, name, nullable=False)
    for name in _COLUMNS:
        op.drop_column(_TABLE, name)


# 四、回填存量模型的渠道归属。
def _backfill_owners() -> None:
    """按配置独立选归属。通用优先，同类依次比较优先级、有效覆盖数、登记时间和 ID。"""
    # 不读取密文或外部引用。无匹配的配置保留空值，同名配置各自保留原 ID。
    op.execute("""
        WITH models AS (
            SELECT id, tenant_id, provider, name, is_active, model_id AS catalog_id
            FROM model_configs
            WHERE channel_id IS NULL AND custom_removed_at IS NULL
              AND NOT is_public AND provider <> 'composite'
              AND NOT (provider = 'speedbear' AND
                       (model_id IS NOT NULL OR config->>'upstream_model_id' IS NOT NULL))
        ),
        candidates AS (
            SELECT m.id AS model_id, m.catalog_id, m.name, m.is_active, c.id AS channel_id,
                   c.model_names = '[]'::jsonb AS generic, c.priority, c.created_at
            FROM models m
            JOIN model_channels c ON c.tenant_id = m.tenant_id AND c.provider = m.provider
            WHERE c.source = 'manual' AND c.is_active
              AND jsonb_typeof(c.model_names) = 'array'
              AND (c.model_names = '[]'::jsonb OR c.model_names ? m.name)
        ),
        coverage AS (
            SELECT channel_id, count(DISTINCT name) FILTER (WHERE is_active) AS enabled
            FROM candidates GROUP BY channel_id
        ),
        owners AS (
            SELECT DISTINCT ON (model_id) model_id, channel_id, catalog_id
            FROM candidates JOIN coverage USING (channel_id)
            ORDER BY model_id, generic DESC, priority DESC, enabled DESC, created_at NULLS LAST, channel_id
        ), assigned AS (
            -- 归属由租户配置和手动渠道决定，平台目录的名称、供应商和下线状态不参与判定。
            UPDATE model_configs m
            SET channel_id = o.channel_id, is_legacy_channel = true,
                model_id = CASE WHEN m.is_composite THEN m.model_id ELSE NULL END
            FROM owners o
            WHERE m.id = o.model_id AND m.channel_id IS NULL
            RETURNING m.channel_id, m.id, o.catalog_id, m.model_id
        ), originals AS (
            SELECT channel_id, jsonb_object_agg(id::text, catalog_id) AS ids
            FROM assigned WHERE catalog_id IS NOT NULL AND model_id IS NULL
            GROUP BY channel_id
        )
        UPDATE model_channels c
        SET extra = jsonb_set(c.extra, '{legacy_catalog_ids}',
            COALESCE(c.extra->'legacy_catalog_ids', '{}'::jsonb) || o.ids)
        FROM originals o WHERE c.id = o.channel_id
    """)
