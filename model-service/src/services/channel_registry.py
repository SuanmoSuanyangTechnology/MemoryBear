"""宿主渠道 registry 适配 + 运行期解析入口（M3，spec §10/§11）。

- 包内 SQL registry 基座 + 本库 ORM 注入：RegistrySQLSource 投影（ModelConfig/
  ModelChannel 行 → 包契约快照；时间列 DateTime → unix ms 在边界换算）
- 进程级共享 ChannelSnapshotCache（TTL 60s）：per-request registry 复用同一实例，
  写路径（ChannelService）经 notify_channel_change 主动失效（本地 + 跨副本广播），
  不依赖 TTL 兜底
- 多副本失效广播（M8 §2.7）：写副本 publish 部署域
  `model:channel-invalidations:<DB_NAME>`，各副本常驻订阅
  （run_channel_invalidation_listener）→ 本地失效；无广播时他副本只能等 TTL 兜底。
  频道按部署作用域隔离：共用 Redis 的不同环境不会互相触发缓存失效；滚动发布期间
  新旧副本频道不同，跨版本副本失效退化为 TTL 兜底。
  广播是 best-effort（Redis 不可用只告警），订阅断连退避重连，二者都不阻塞写读主流程
- sync/async 双读：管理面/worker/同步链路用 resolve_config_sync；异步链路用
  resolve_config_async（GC#11：async 上下文禁止 sync session）
- 宿主 tenant_id 在入口归一为 UUID（_normalize_tenant_id）：同一租户身份在宿主存在
  str 形态（如 Redis 缓存命中的 workspace→tenant 查询），包内身份比较按 UUID 语义
- 组合 config（provider=composite）走 resolve_composite_sync/async：config JSON `members[]`
  → 自备成员按配置 ID 定位，旧成员缺失时按名称合成。usage 归因仍按入口分组 ID。
  → 成员渠道匹配与展平编排在包内（resolve_composite_head），本层取首个可解密候选
  及其后候选切片
- 换渠道计划（spec §11.2）：resolve_config_plan_sync/async、resolve_composite_plan_sync/async
  返回 ResolvedWithPlan(resolved, FailoverPlan)——与解析同路径同查询次数；plan 只含快照/
  密文候选（candidates[0] 恒为实际首发渠道），cipher 由消费方注入
- 密文解密收敛在 resolve_and_chain_from_pool / resolve_composite_head（cipher 注入）；本模块不落明文
- 候选探测（管理面脱敏展示/渠道可用性/启用预检共用）：candidate_channels_sync/async
  （单 config）与 candidate_channels_batch_sync（列表页，两次查询上限）；只匹配不解密，
  组合可用性 = 成员候选并集非空
- least-used（D14/§11.1）：同精确度同 priority 内按 usage_load 派生的窗口用量升序选路
  （渠道行不落计数器）；开关/窗口/降级语义在 app.services.usage_load，关闭或聚合失败时
  退化为 created_at asc

错误契约：config 行不存在返回 None；存在但不可解析（未启用/无候选/解密失败等）
抛 RedBearModelError 子类，由调用方按解析开关决定兜底或降级。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from auth_sdk.pubsub import run_pubsub_listener
from pydantic import ValidationError
from redbear_model import (
    AsyncSQLChannelRegistry,
    ChannelSnapshot,
    ChannelSnapshotCache,
    CompositeMember,
    CompositeMemberConfig,
    FailoverCandidate,
    FailoverPlan,
    LoadBalanceStrategy,
    ModelConfigSnapshot,
    ModelProfile,
    ModelProvider,
    NoAvailableChannelError,
    RegistrySQLSource,
    ResolvedModelConfig,
    SyncSQLChannelRegistry,
    composite_candidate_chain,
    ordered_channel_candidates,
    resolve_and_chain_from_pool,
    resolve_composite_head,
)
from redbear_model.providers.openai import OPENAI_CHAT_PROVIDERS, OPENAI_EMBEDDING_PROVIDERS
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import Select, String, cast, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, aliased, joinedload

from ..config import current_settings
from ..db import DatabaseManager
from ..infrastructure.redis import get_async_client, get_sync_client
from ..infrastructure.redis_cache import invalidate_workspace_model_options
from ..models.models_model import LLM_FAMILY_TYPES, ModelBase, ModelChannel, ModelConfig
from ..schemas.model_schema import CompositeMemberSpec, parse_member_specs
from ..utils.datetime_utils import to_timestamp_ms
from .channel_service import cipher_from_env
from .embedding_space import compatible, evidence, has_prior_use
from .tenant_migration import handle_cutover
from .usage_load import channel_loads_async, channel_loads_sync

_CHANNEL_CACHE_TTL_MS = 60_000
_shared_cache = ChannelSnapshotCache(ttl_ms=_CHANNEL_CACHE_TTL_MS)

# 多副本失效广播：写副本 publish、各副本订阅后本地失效（M8 §2.7）
_INSTANCE_ID = f"{socket.gethostname()}:{os.getpid()}"
_RECONNECT_BASE_DELAY_S = 1.0
_RECONNECT_MAX_DELAY_S = 30.0

logger = logging.getLogger(__name__)


def channel_invalidation_channel() -> str:
    """Return the deployment-scoped channel invalidation pub/sub channel."""

    return current_settings().model_channel_invalidation_channel_name


@dataclass(frozen=True)
class ResolvedWithPlan:
    """运行期解析结果 + 换渠道计划（plan.candidates[0] 恒为本次实际首发渠道）。"""

    resolved: ResolvedModelConfig
    plan: FailoverPlan


def _normalize_tenant_id(tenant_id: uuid.UUID | str | None) -> uuid.UUID | None:
    """宿主租户身份过包边界归一为 UUID。

    宿主多处（如 Redis 缓存的 workspace→tenant 查询）会把同一身份以 str 传递，
    而包内身份比较是 UUID 直接比较：str 会被误判为跨租户（ModelAccessDeniedError）
    或令组合成员全部不可见。归一后语义不变，非法输入按编程错误快速失败。
    """
    if tenant_id is None or isinstance(tenant_id, uuid.UUID):
        return tenant_id
    return uuid.UUID(str(tenant_id))


def _created_ms(value) -> int:
    """裸 datetime 按 UTC 解释（DB 存裸 UTC）；快照契约非可选，缺省 0。"""

    ms = to_timestamp_ms(value)
    return ms if ms is not None else 0


_PLATFORM_TYPES = (*LLM_FAMILY_TYPES, "embedding", "rerank")


def _profile_members(row: ModelConfig) -> tuple[CompositeMember, ...]:
    """组合声明装配（provider=composite 才解析 members[]，其余恒空）。"""
    try:
        provider = ModelProvider(row.provider)
    except ValueError:
        return ()
    if provider is not ModelProvider.COMPOSITE:
        return ()
    raw = (row.config or {}).get("members")
    if row.type not in _PLATFORM_TYPES or not isinstance(raw, list):
        return tuple(parse_member_specs(row.config))
    members: dict[MemberKey, CompositeMember] = {}
    for item in raw:
        try:
            member: CompositeMember = CompositeMemberSpec.model_validate(item)
        except ValidationError:
            if not isinstance(item, dict) or item.get("provider") != ModelProvider.SPEEDBEAR:
                continue
            # 脏的平台声明必须留在原位，空名称无法命中受管目录。
            member = CompositeMember(provider=ModelProvider.SPEEDBEAR, model_name="")
        members.setdefault(member.key, member)
    return tuple(members.values())


def to_profile(row: ModelConfig) -> ModelProfile:
    """ORM 行 → 契约 profile（读侧唯一构造点，spec §13.5）。

    两态（`from_stored_fields`）：三新列非空 = 新口径行只读新列；为空回退旧列换算
    （回滚窗口旧镜像写入行）；chat→llm 归一、未知枚举跳过在包内收敛。
    """
    return ModelProfile.from_stored_fields(
        model_id=row.id,
        tenant_id=row.tenant_id,
        type=row.type,
        provider=row.provider,
        input_modalities=getattr(row, "input_modalities", None) or (),
        output_modalities=getattr(row, "output_modalities", None) or (),
        features=getattr(row, "features", None) or (),
        capabilities=row.capability or (),
        is_omni=bool(row.is_omni),
        members=_profile_members(row),
    )


#: 运行期不外发的 config JSON 簿记键：``model_configs.config`` 的运行期语义 = provider
#: 透传参数（openai 兼容族并进构造器 kwargs，dashscope 分桶 extra_body），企业侧
#: SpeedBear 导入（enterprise_ext.model.build_model_row）在同一 JSON 里追加上游登记
#: 簿记——簿记键透传会在 provider 构造/SDK create() 处以 unexpected keyword 崩掉
#: （2026-10-08 回归：系统公共 speedbear 模型 invoke 全挂）。在 ORM→快照单一构造点
#: 剥除，LLM/embedding/rerank/媒体全族覆盖；写入侧保留（查重等管理逻辑仍读原行）。
_CONFIG_BOOKKEEPING_KEYS = frozenset(
    {"upstream_model_id", "provider_type", "embedding_space", "embedding_space_pending", "members"}
)


#: 逐请求参数并进 ``provider_params`` 的键（与宿主 LLM 节点 extra_params 同口径）：
#: 采样/开关类由 provider 层分桶（dashscope 进 extra_body，其余进构造器）；tools/tool_choice
#: 不在此列（经 ``bind_tools`` 绑定，落进 provider_params 会被构造器静默吞掉），
#: default_headers 也不在（请求头不过线）。
LLM_MERGE_KEYS = (
    "response_format",
    "temperature",
    "top_p",
    "top_k",
    "max_tokens",
    "stop",
    "seed",
    "repetition_penalty",
    "frequency_penalty",
    "presence_penalty",
    "enable_search",
    "deep_thinking",
    "thinking_budget_tokens",
    "json_output",
)


def supports_custom(provider: str, family: str) -> bool:
    if family in LLM_FAMILY_TYPES:
        return provider in OPENAI_CHAT_PROVIDERS
    return family == "embedding" and provider in OPENAI_EMBEDDING_PROVIDERS


def custom_callable(row: ModelConfig) -> bool:
    """自定义模型只开放有声明的兼容对话和文本向量，不走旧档案的能力兜底。"""
    if row.custom_removed_at is not None or not row.is_active or row.is_public:
        return False
    if not supports_custom(str(row.provider), str(row.type)) or "text" not in row.input_modalities:
        return False
    return str(row.type) == "embedding" or "text" in row.output_modalities


def _config_snapshot(row: ModelConfig) -> ModelConfigSnapshot:
    custom = row.custom_channel_id is not None
    if custom and not custom_callable(row):
        raise NoAvailableChannelError(row.id, str(row.provider), str(row.name))
    return ModelConfigSnapshot(
        model_config_id=row.id,
        custom_channel_id=row.custom_channel_id,
        platform_model_id=platform_model_id(row)
        if row.provider == ModelProvider.SPEEDBEAR and not custom else None,
        embedding_space_pending=(row.config or {}).get("embedding_space_pending") is True,
        embedding_space=(row.config or {}).get("embedding_space")
        if row.provider == ModelProvider.COMPOSITE and row.type == "embedding" else None,
        tenant_id=row.tenant_id,
        provider=ModelProvider(row.provider),
        name=row.name,
        is_active=row.is_active,
        is_public=row.is_public,
        is_deprecated=bool(row.model_base and row.model_base.is_deprecated),
        load_balance_strategy=LoadBalanceStrategy(
            row.load_balance_strategy or LoadBalanceStrategy.NONE
        ),
        profile=to_profile(row),
        config={
            key: value
            for key, value in dict(row.config or {}).items()
            if key not in _CONFIG_BOOKKEEPING_KEYS and (not custom or key in LLM_MERGE_KEYS)
        },
    )


def _channel_snapshot(row: ModelChannel) -> ChannelSnapshot:
    return ChannelSnapshot(
        id=row.id,
        tenant_id=row.tenant_id,
        provider=row.provider,
        model_names=tuple(row.model_names or []),
        api_base=row.effective_api_base,
        credential_encrypted=row.credential_encrypted,
        credential_sha256=row.credential_sha256,
        credential_masked=row.credential_masked,
        is_active=row.is_active,
        priority=row.priority,
        cooldown_until_ms=row.cooldown_until_ms,
        source=row.source,
        custom_protocol=row.custom_protocol,
        extra=dict(row.extra or {}),
        created_at_ms=_created_ms(row.created_at),
        updated_at_ms=_created_ms(row.updated_at),
    )


SOURCE = RegistrySQLSource(
    config_mapper=ModelConfig,
    channel_mapper=ModelChannel,
    config_snapshot=_config_snapshot,
    channel_snapshot=_channel_snapshot,
    config_load_options=(joinedload(ModelConfig.model_base),),
)


def _linked_public(row: ModelConfig) -> bool:
    return bool(
        row.is_public
        and row.provider not in (ModelProvider.SPEEDBEAR, ModelProvider.COMPOSITE)
        and not (row.model_base and row.model_base.is_deprecated)
    )


def _public_targets(tenant: uuid.UUID, ids: list[uuid.UUID]):
    # 只读本租户经预检确认的 ID 对，不因同名新建或公开配置变更改选凭据。
    public = aliased(ModelConfig)
    return (
        select(public.id, ModelConfig)
        .select_from(ModelChannel)
        .join(ModelConfig, ModelConfig.custom_channel_id == ModelChannel.id)
        .join(public, ModelChannel.extra["public_bindings"][cast(public.id, String)].astext
              == cast(ModelConfig.id, String))
        .options(joinedload(ModelConfig.model_base))
        .where(
            ModelChannel.tenant_id == tenant, ModelChannel.source == "custom",
            ModelConfig.tenant_id == tenant, ModelConfig.is_public.is_(False),
            public.id.in_(ids), public.is_public.is_(True), public.is_active.is_(True),
            public.name == ModelConfig.name, public.provider == ModelConfig.provider,
        )
    )


async def public_target(db: AsyncSession, row: ModelConfig, tenant: uuid.UUID) -> ModelConfig:
    if not _linked_public(row):
        return row
    target = (await db.execute(_public_targets(tenant, [row.id]))).one_or_none()
    return target[1] if target else row


def _bound_channel(config: ModelConfigSnapshot, tenant_id: uuid.UUID):
    # 直接按绑定 ID 读取当前归属和状态，避免缓存失效广播丢失后继续发送旧凭据。
    return select(ModelChannel).where(
        ModelChannel.id == config.custom_channel_id,
        ModelChannel.tenant_id == tenant_id,
        ModelChannel.is_active.is_(True),
    )


def _resolve_plan_sync(
    registry: SyncSQLChannelRegistry,
    config_id: uuid.UUID,
    tenant_id: uuid.UUID | None,
    config_row: ModelConfig | None = None,
) -> ResolvedWithPlan | None:
    # config_row：调用方已加载 ORM 行时直接投影，省一次 SELECT（两者语义一致）
    if config_row is not None and tenant_id is not None and _linked_public(config_row):
        linked = registry.db.execute(_public_targets(tenant_id, [config_id])).one_or_none()
        if linked is not None:
            config_row = linked[1]
    config = SOURCE.config_snapshot(config_row) if config_row is not None else registry.get_config(config_id)
    if config is None:
        return None
    effective_tenant = _normalize_tenant_id(tenant_id) or config.tenant_id
    if config.custom_channel_id is not None:
        rows = registry.db.scalars(_bound_channel(config, effective_tenant))
        channels = [_channel_snapshot(row) for row in rows]
        loads = None
    else:
        channels = registry.get_active_channels(effective_tenant, provider=config.provider)
        loads = channel_loads_sync(registry.db, effective_tenant)
    resolved, chain = resolve_and_chain_from_pool(
        config,
        channels,
        tenant_id=effective_tenant,
        cipher=cipher_from_env(),
        loads=loads,
    )
    plan = FailoverPlan(
        entry=config,
        tenant_id=effective_tenant,
        candidates=tuple(
            FailoverCandidate(config=config, channel=channel) for channel in chain
        ),
    )
    return ResolvedWithPlan(resolved=resolved, plan=plan)


async def _resolve_plan_async(
    registry: AsyncSQLChannelRegistry,
    config_id: uuid.UUID,
    tenant_id: uuid.UUID | None,
    config_row: ModelConfig | None = None,
    *,
    require_manual: bool = False,
) -> ResolvedWithPlan | None:
    """异步镜像（GC#11）：AsyncSQLChannelRegistry 的两个读方法均为协程，必须 await。"""
    config = (
        SOURCE.config_snapshot(config_row)
        if config_row is not None
        else await registry.get_config(config_id)
    )
    if config is None:
        return None
    effective_tenant = _normalize_tenant_id(tenant_id) or config.tenant_id
    if config.custom_channel_id is not None:
        rows = await registry.db.scalars(_bound_channel(config, effective_tenant))
        channels = [_channel_snapshot(row) for row in rows]
        loads = None
    else:
        channels = await registry.get_active_channels(effective_tenant, provider=config.provider)
        # 切换后，私有 SpeedBear 只允许来源明确的自备渠道，混用平台时在解密前停止。
        if require_manual and any(
            ch.source != "manual" and ch.covers(config.name) for ch in channels
        ):
            raise NoAvailableChannelError(config.model_config_id, config.provider, config.name)
        loads = await channel_loads_async(registry.db, effective_tenant)
    resolved, chain = resolve_and_chain_from_pool(
        config,
        channels,
        tenant_id=effective_tenant,
        cipher=cipher_from_env(),
        loads=loads,
    )
    plan = FailoverPlan(
        entry=config,
        tenant_id=effective_tenant,
        candidates=tuple(
            FailoverCandidate(config=config, channel=channel) for channel in chain
        ),
    )
    return ResolvedWithPlan(resolved=resolved, plan=plan)


def resolve_config_sync(
    db: Session,
    config_id: uuid.UUID,
    tenant_id: uuid.UUID | None = None,
    config_row: ModelConfig | None = None,
) -> ResolvedModelConfig | None:
    """同步解析（管理面/worker/同步链路）：快照池命中即不查库。

    config_row 非空时直接投影该行（调用方已持有 ORM 实例，省一次 SELECT）。
    """
    outcome = _resolve_plan_sync(
        SyncSQLChannelRegistry(db, SOURCE, cache=_shared_cache),
        config_id,
        tenant_id,
        config_row,
    )
    return None if outcome is None else outcome.resolved


async def resolve_config_async(
    db: AsyncSession,
    config_id: uuid.UUID,
    tenant_id: uuid.UUID | None = None,
    config_row: ModelConfig | None = None,
) -> ResolvedModelConfig | None:
    """异步解析（运行期 async 链路）；config_row 语义同 sync 版。"""
    outcome = await _resolve_plan_async(
        AsyncSQLChannelRegistry(db, SOURCE, cache=_shared_cache),
        config_id,
        tenant_id,
        config_row,
    )
    return None if outcome is None else outcome.resolved


def resolve_config_plan_sync(
    db: Session,
    config_id: uuid.UUID,
    tenant_id: uuid.UUID | None = None,
    config_row: ModelConfig | None = None,
) -> ResolvedWithPlan | None:
    """同步解析 + 换渠道计划（spec §11.2）；与 resolve_config_sync 同路径同查询次数。"""
    return _resolve_plan_sync(
        SyncSQLChannelRegistry(db, SOURCE, cache=_shared_cache),
        config_id,
        tenant_id,
        config_row,
    )


async def resolve_config_plan_async(
    db: AsyncSession,
    config_id: uuid.UUID,
    tenant_id: uuid.UUID | None = None,
    config_row: ModelConfig | None = None,
    *,
    require_manual: bool = False,
) -> ResolvedWithPlan | None:
    """异步态解析 + 换渠道计划（GC#11：async 链路禁止 sync session）。"""
    return await _resolve_plan_async(
        AsyncSQLChannelRegistry(db, SOURCE, cache=None if require_manual else _shared_cache),
        config_id,
        tenant_id,
        config_row,
        require_manual=require_manual,
    )


def invalidate_channel_cache(
    tenant_id: uuid.UUID | None = None,
    provider: str | None = None,
) -> bool:
    """本地失效渠道快照缓存（同租户全量键一并失效，见包内缓存语义）。

    订阅端与回滚补偿路径用本函数；写路径用 ``notify_channel_change``（本地 + 广播）。
    """
    _shared_cache.invalidate(tenant_id, provider)
    # workspace 模型候选按渠道可用性过滤，渠道态变更须同步失效（tenant_id 为空时 no-op）
    return invalidate_workspace_model_options((tenant_id,))


def notify_channel_change(
    tenant_id: uuid.UUID | None = None,
    provider: str | None = None,
) -> None:
    """写路径入口：本地失效 + 跨副本失效广播。

    先本地后广播：广播是 best-effort，Redis 不可用时本副本已生效，他副本退回 TTL 兜底。
    """
    invalidate_channel_cache(tenant_id, provider)
    broadcast_channel_invalidation(tenant_id, provider)


def broadcast_channel_invalidation(
    tenant_id: uuid.UUID | None = None,
    provider: str | None = None,
) -> None:
    """向其他副本广播渠道失效；广播失败只告警，不影响写路径与本地失效。"""
    payload = json.dumps(
        {
            "origin": _INSTANCE_ID,
            "tenant_id": str(tenant_id) if tenant_id is not None else None,
            "provider": provider,
        },
        separators=(",", ":"),
    )
    try:
        get_sync_client().publish(channel_invalidation_channel(), payload)
    except Exception:
        logger.warning(
            "渠道失效广播失败（本地已失效，他副本退回 TTL 兜底）: tenant=%s provider=%s",
            tenant_id,
            provider,
            exc_info=True,
        )


def apply_channel_invalidation(payload: str | bytes | dict) -> bool:
    """订阅侧：广播载荷 → 本地失效；返回是否实际失效。

    畸形/未知/自环载荷告警后忽略（前向兼容，单条坏消息不炸订阅循环）。tenant_id 必须
    存在且合法：广播由写路径发出，恒有租户；缺租户的载荷若当全量失效处理，会把一次
    脏消息放大成整进程缓存清空。
    """
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", errors="replace")
    try:
        parsed = payload if isinstance(payload, dict) else json.loads(payload)
    except (TypeError, ValueError):
        logger.warning("渠道失效广播载荷非 JSON，已忽略: %r", payload)
        return False
    if not isinstance(parsed, dict):
        logger.warning("渠道失效广播载荷非对象，已忽略: %r", payload)
        return False
    if parsed.get("origin") == _INSTANCE_ID:
        return False  # 自身广播：写路径已本地失效（防自环）
    try:
        tenant_id = uuid.UUID(str(parsed["tenant_id"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        logger.warning("渠道失效广播 tenant_id 缺失或非法，已忽略: %r", payload)
        return False
    provider = parsed.get("provider")
    if provider is not None and not isinstance(provider, str):
        logger.warning("渠道失效广播 provider 非法，已忽略: %r", payload)
        return False
    invalidate_channel_cache(tenant_id, provider)
    logger.info(
        "已应用他副本渠道失效: tenant=%s provider=%s origin=%s",
        tenant_id,
        provider,
        parsed.get("origin"),
    )
    return True


async def run_channel_invalidation_listener(database: DatabaseManager) -> None:
    """常驻订阅他副本的渠道失效广播；断订阅退避重连，不阻塞主流程。

    本地失效经 ``asyncio.to_thread``：``invalidate_channel_cache`` 内含同步 Redis 删除，
    事件循环内直调会阻塞（GC#11）。取消（进程收尾）即退出，重连退避不吞取消。
    """
    channel = channel_invalidation_channel()

    # Idle socket timeouts on the shared client are routine (redis-py drops the
    # socket on timeout): keep that whole reconnect at debug. Real faults stay
    # warnings so actual subscription problems remain visible.
    idle_reconnect = False

    async def _on_subscribed() -> None:
        log = logger.debug if idle_reconnect else logger.info
        log(
            "渠道失效订阅就绪: channel=%s instance=%s",
            channel,
            _INSTANCE_ID,
        )

    async def _on_interrupted(exc: Exception, delay: float) -> None:
        nonlocal idle_reconnect
        if isinstance(exc, RedisTimeoutError):
            idle_reconnect = True
            logger.debug("渠道失效订阅空闲超时，%.1fs 后重连", delay)
            return
        idle_reconnect = False
        logger.warning("渠道失效订阅中断，%.1fs 后重连: %s", delay, exc)

    # 同租户按发布顺序完成。长流排空不阻塞其他租户的切换和普通失效广播。
    pending: dict[uuid.UUID, asyncio.Task[None]] = {}

    async def _cutover(tenant, data, previous) -> None:
        try:
            if previous is not None:
                await previous
            await handle_cutover(data, database, _INSTANCE_ID, await get_async_client())
        except Exception:
            logger.warning("租户模型切换未确认: tenant=%s", tenant, exc_info=True)
        finally:
            if pending.get(tenant) is asyncio.current_task():
                del pending[tenant]

    async def _on_message(message) -> None:
        data = message.get("data") if isinstance(message, dict) else None
        if data is None:
            return
        try:
            parsed = json.loads(data)
            if isinstance(parsed, dict) and "cutover" in parsed:
                tenant = uuid.UUID(parsed["tenant_id"])
                pending[tenant] = tasks.create_task(_cutover(tenant, parsed, pending.get(tenant)))
            else:
                await asyncio.to_thread(apply_channel_invalidation, parsed)
        except Exception:
            logger.warning("应用渠道失效广播失败: %r", data, exc_info=True)

    async with asyncio.TaskGroup() as tasks:
        await run_pubsub_listener(
            get_async_client,
            channel,
            _on_message,
            on_subscribed=_on_subscribed,
            on_interrupted=_on_interrupted,
            base_delay=_RECONNECT_BASE_DELAY_S,
            max_delay=_RECONNECT_MAX_DELAY_S,
        )


def parse_members(config: dict | None) -> list[tuple[str, str]]:
    """仅旧成员按名称关联普通渠道。"""
    return [(m.provider, m.model_name) for m in parse_member_specs(config) if m.model_config_id is None]


MemberKey = uuid.UUID | tuple[str, str]


def _member_keys(config: ModelConfigSnapshot) -> list[MemberKey]:
    return [member.key for member in config.profile.members]


@dataclass(frozen=True)
class _MemberIndex:
    rows: dict[MemberKey, ModelConfig]
    deprecated_pairs: frozenset[tuple[str, str]]


def _member_queries(tenant_id: uuid.UUID, keys: Sequence[MemberKey]):
    """ID 仅匹配自备配置，旧名称仅匹配普通配置，批量读取绑定和目录状态。"""
    ids = [key for key in keys if isinstance(key, uuid.UUID)]
    pairs = [key for key in keys if isinstance(key, tuple)]
    configs = (
        select(ModelConfig)
        .options(joinedload(ModelConfig.model_base))
        .where(
            ModelConfig.tenant_id == tenant_id,
            ModelConfig.provider != ModelProvider.COMPOSITE,
            or_(
                ModelConfig.id.in_(ids) & ModelConfig.custom_channel_id.is_not(None),
                ModelConfig.custom_channel_id.is_(None)
                & tuple_(ModelConfig.provider, ModelConfig.name).in_(pairs),
            ),
        )
        .order_by(ModelConfig.is_active.desc(), ModelConfig.created_at.desc().nullslast())
    )
    deprecated = select(ModelBase.provider, ModelBase.name).where(
        ModelBase.is_deprecated.is_(True),
        tuple_(ModelBase.provider, ModelBase.name).in_(pairs),
    )
    return configs, deprecated if pairs else None


def _member_index(rows, deprecated) -> _MemberIndex:
    index: dict[MemberKey, ModelConfig] = {}
    for row in rows:
        key = row.id if row.custom_channel_id is not None else (row.provider, row.name)
        index.setdefault(key, row)
    return _MemberIndex(index, frozenset((provider, name) for provider, name in deprecated))


def _member_configs_sync(
    db: Session, tenant_id: uuid.UUID, pairs: Sequence[MemberKey]
) -> _MemberIndex:
    configs, deprecated = _member_queries(tenant_id, pairs)
    return _member_index(
        db.scalars(configs), db.execute(deprecated) if deprecated is not None else ()
    )


async def _member_configs_async(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    pairs: Sequence[MemberKey],
) -> _MemberIndex:
    configs, deprecated = _member_queries(tenant_id, pairs)
    return _member_index(
        await db.scalars(configs), await db.execute(deprecated) if deprecated is not None else ()
    )


def _synthesized_member(
    composite: ModelConfigSnapshot,
    tenant_id: uuid.UUID,
    pair: tuple[str, str],
) -> ModelConfigSnapshot | None:
    """无同租户 config 的成员声明 → 按声明合成快照（config 为可选增强）。

    组合 name 是别名而非真实模型名，成员声明的 (provider, model_name) 即真实调用名
    （回填来源：association 绑定 key 行的 provider/model_name）。合成口径：类型随组合、
    能力/参数留空（不虚报，人工补 config 后自然增强）、usage 归因到组合 id；
    provider 非枚举 / 嵌套组合 → 跳过告警。
    """
    try:
        provider = ModelProvider(pair[0])
    except ValueError:
        logger.warning("composite member provider unknown, skipped: %s/%s", pair[0], pair[1])
        return None
    if provider is ModelProvider.COMPOSITE:
        logger.warning("nested composite member skipped: %s/%s", pair[0], pair[1])
        return None
    return ModelConfigSnapshot(
        model_config_id=composite.model_config_id,
        tenant_id=tenant_id,
        provider=provider,
        name=pair[1],
        is_active=True,
        is_public=False,
        profile=ModelProfile.from_legacy_fields(
            model_id=composite.model_config_id,
            tenant_id=tenant_id,
            type=composite.profile.type,
            provider=provider,
        ),
    )


def _composite_members(
    composite: ModelConfigSnapshot,
    tenant_id: uuid.UUID,
    index: _MemberIndex,
    *,
    specs: Sequence[CompositeMember] | None = None,
) -> list[CompositeMemberConfig]:
    """自备成员保留实际 ID，失效时绝不按名称合成。用量归因入口由 plan.entry 提供。"""
    members = []
    if specs is None:
        specs = composite.profile.members
    for spec in specs:
        row = index.rows.get(spec.key)
        pair = (spec.provider, spec.model_name)
        if row is not None and row.model_base is not None and row.model_base.is_deprecated:
            continue
        if spec.model_config_id is not None:
            if (row is None or (row.provider, row.name) != pair or not custom_callable(row)
                    or composite.tenant_id != tenant_id or composite.is_public):
                continue
            snapshot = SOURCE.config_snapshot(row)
            if snapshot.profile.type != composite.profile.type:
                continue
        elif row is not None:
            snapshot = SOURCE.config_snapshot(row)
        elif pair not in index.deprecated_pairs:
            snapshot = _synthesized_member(composite, tenant_id, pair)
            if snapshot is None:
                continue
        else:
            continue
        members.append(CompositeMemberConfig(config=snapshot, model_name=spec.model_name))
    return members


@dataclass(frozen=True)
class PlatformMember:
    """保留声明位置。缺失、重名、非受管配置都不能按普通渠道合成。"""

    config: ModelConfigSnapshot | None
    reason: str | None = None
    model_id: object = None
    channel: ChannelSnapshot | None = None
    skip_if_cooled: bool = False


def platform_model_id(row: ModelConfig) -> str | int | None:
    """新配置以关联目录为准。未关联的旧公共配置只能用上游目录 ID 精确匹配。"""
    upstream = (row.config or {}).get("upstream_model_id")
    if row.model_id is None:
        return upstream if row.is_public else None
    base = row.model_base
    if (
        base is None or base.provider != ModelProvider.SPEEDBEAR
        or base.upstream_catalog_id is None or base.name != row.name
        or (upstream is not None and str(upstream) != str(base.upstream_catalog_id))
    ):
        return None
    return str(base.upstream_catalog_id)


def _platform_configs(names: set[str], tenant_id: uuid.UUID) -> Select[tuple[ModelConfig]]:
    return select(ModelConfig).options(joinedload(ModelConfig.model_base)).where(
        ModelConfig.is_public.is_(True) | (
            (ModelConfig.tenant_id == tenant_id) & ModelConfig.model_id.is_not(None)
        ),
        ModelConfig.provider == ModelProvider.SPEEDBEAR,
        ModelConfig.name.in_(names),
        ModelConfig.custom_channel_id.is_(None),
        ModelConfig.custom_removed_at.is_(None),
    )


def _platform_index(rows: Sequence[ModelConfig]) -> dict[str, ModelConfig | None]:
    catalog: dict[str, ModelConfig | None] = {}
    for row in rows:
        name = str(row.name)
        catalog[name] = row if name not in catalog else None
    return catalog


def management_members(
    db: Session, tenant_id: uuid.UUID, keys: set[MemberKey], *, lock: bool = False,
) -> dict[MemberKey, ModelConfig | None]:
    """管理面只认真实配置。受管目录按名称唯一匹配，自备 ID 只查本租户。"""
    names = {k[1] for k in keys if isinstance(k, tuple) and k[0] == ModelProvider.SPEEDBEAR}
    private = [k for k in keys if isinstance(k, uuid.UUID) or k[0] != ModelProvider.SPEEDBEAR]
    result: dict[MemberKey, ModelConfig | None] = {}
    if private:
        query, _ = _member_queries(tenant_id, private)
        if lock:
            query = query.order_by(ModelConfig.id).with_for_update(read=True, of=ModelConfig)
        rows = db.scalars(query.where(ModelConfig.custom_removed_at.is_(None)))
        result.update(_member_index(rows, ()).rows)
    if names:
        query = _platform_configs(names, tenant_id)
        if lock:
            query = query.order_by(ModelConfig.id).with_for_update(read=True, of=ModelConfig)
        catalog = _platform_index(db.scalars(query).all())
        result.update({(ModelProvider.SPEEDBEAR, name): row for name, row in catalog.items()})
    return result


async def platform_candidates(
    db: AsyncSession, entry: ModelConfigSnapshot, tenant_id: uuid.UUID
) -> list[PlatformMember | FailoverCandidate]:
    """批量解析混合分组。平台绑定留到实际轮到该成员时核验。"""
    specs = entry.profile.members
    names = {m.model_name for m in specs if m.provider == ModelProvider.SPEEDBEAR}
    catalog = _platform_index((await db.scalars(_platform_configs(names, tenant_id))).all())

    private = tuple(m for m in specs if m.provider != ModelProvider.SPEEDBEAR or m.model_config_id)
    chains: dict[MemberKey, list[FailoverCandidate]] = {}
    channels = await AsyncSQLChannelRegistry(db, SOURCE).get_active_channels(tenant_id)
    platform_channel = next(
        (ch for ch in channels if ch.source == "platform" and ch.provider == ModelProvider.SPEEDBEAR),
        None,
    )
    # 旧分组只记供应商与名称。存在同名手动凭据时无法判定账户，不替用户选择项目 Key。
    for channel in channels:
        if channel.provider == ModelProvider.SPEEDBEAR and channel.source != "platform":
            for name in names if channel.is_provider_level else channel.model_names:
                catalog[name] = None
    if private:
        index = await _member_configs_async(db, tenant_id, [m.key for m in private])
        by_id = {ch.id: ch for ch in channels}
        pools: dict[str, list[ChannelSnapshot]] = {}
        for channel in channels:
            if channel.source == "manual":
                pools.setdefault(channel.provider, []).append(channel)
        loads = await channel_loads_async(db, tenant_id)
        for member in _composite_members(entry, tenant_id, index, specs=private):
            config = member.config
            key: MemberKey
            if config.custom_channel_id is not None:
                key = config.model_config_id
                bound = by_id.get(config.custom_channel_id)
                pool = [bound] if bound is not None else []
            else:
                key = (config.provider, member.model_name)
                pool = pools.get(config.provider, [])
            chains[key] = [
                FailoverCandidate(config, channel, member.model_name)
                for channel in ordered_channel_candidates(
                    config, pool, tenant_id=tenant_id, loads=loads, validate_access=False
                )
            ]

    # 全冷却时照常按原序尝试。平台即使冷却也保留位置，实际复核权限后才能跳过。
    cooled: set[uuid.UUID] = set()
    if current_settings().model_channel_cooldown_enabled:
        from .channel_cooldown import is_cooled

        now = int(time.time() * 1000)
        cooled = {c.id for c in channels if is_cooled(c, now_ms=now)}
    warm_private = any(c.channel.id not in cooled for chain in chains.values() for c in chain)
    if not warm_private and not any(
        c.source == "platform" and c.provider == ModelProvider.SPEEDBEAR and c.id not in cooled
        for c in channels
    ):
        cooled.clear()
    candidates: list[PlatformMember | FailoverCandidate] = []
    for spec in specs:
        if spec.provider == ModelProvider.SPEEDBEAR and spec.model_config_id is None:
            if not spec.model_name:
                candidates.append(PlatformMember(None, "平台成员声明无效"))
            elif spec.model_name not in catalog:
                candidates.append(PlatformMember(None, "平台目录缺少该模型"))
            elif catalog[spec.model_name] is None:
                candidates.append(PlatformMember(None, "平台成员来源不明确"))
            else:
                member_row = catalog[spec.model_name]
                assert member_row is not None
                candidates.append(PlatformMember(
                    SOURCE.config_snapshot(member_row),
                    model_id=platform_model_id(member_row),
                    channel=platform_channel,
                    skip_if_cooled=warm_private and bool(cooled),
                ))
        else:
            candidates.extend(c for c in chains.get(spec.key, ()) if c.channel.id not in cooled)
    return candidates


def _composite_unresolvable(composite: ModelConfigSnapshot, detail: str) -> NoAvailableChannelError:
    return NoAvailableChannelError(
        composite.model_config_id,
        str(composite.provider),
        composite.name,
        detail,
    )


def resolve_composite_sync(
    db: Session,
    config_row: ModelConfig,
    tenant_id: uuid.UUID | None = None,
) -> ResolvedModelConfig:
    """组合 config 解析（sync）：members → 成员 config 批量查/按声明合成 → 全量渠道池 → 包内编排取首候选。"""
    return resolve_composite_plan_sync(db, config_row, tenant_id).resolved


async def resolve_composite_async(
    db: AsyncSession,
    config_row: ModelConfig,
    tenant_id: uuid.UUID | None = None,
) -> ResolvedModelConfig:
    """组合 config 解析（async，GC#11：异步链路禁止 sync session）。"""
    return (await resolve_composite_plan_async(db, config_row, tenant_id)).resolved


def _key_members(composite: ModelConfigSnapshot) -> Sequence[CompositeMember]:
    """旧的取 Key 接口无法执行平台准入，只能返回首个平台成员之前的自备候选。"""
    members = composite.profile.members
    if composite.profile.type in _PLATFORM_TYPES:
        for index, member in enumerate(members):
            if member.provider == ModelProvider.SPEEDBEAR and member.model_config_id is None:
                return members[:index]
    return members


def resolve_composite_plan_sync(
    db: Session,
    config_row: ModelConfig,
    tenant_id: uuid.UUID | None = None,
) -> ResolvedWithPlan:
    """组合解析 + 换渠道计划（sync）：取首个可解密候选，计划链自该位切片。"""
    composite = SOURCE.config_snapshot(config_row)
    effective_tenant = _normalize_tenant_id(tenant_id) or composite.tenant_id
    specs = _key_members(composite)
    pairs = [m.key for m in specs]
    if not pairs:
        raise _composite_unresolvable(composite, "composite config declares no members")
    members = _composite_members(
        composite, effective_tenant, _member_configs_sync(db, effective_tenant, pairs), specs=specs
    )
    if not members:
        raise _composite_unresolvable(
            composite, "composite members unresolved (deprecated/nested/invalid provider)"
        )
    channels = SyncSQLChannelRegistry(db, SOURCE, cache=_candidate_cache(composite)).get_active_channels(
        effective_tenant, provider=None
    )
    return _resolve_members(composite, members, channels, effective_tenant, channel_loads_sync(db, effective_tenant))


async def resolve_composite_plan_async(
    db: AsyncSession,
    config_row: ModelConfig,
    tenant_id: uuid.UUID | None = None,
) -> ResolvedWithPlan:
    """组合解析 + 换渠道计划（async，GC#11：异步链路禁止 sync session）。"""
    composite = SOURCE.config_snapshot(config_row)
    effective_tenant = _normalize_tenant_id(tenant_id) or composite.tenant_id
    specs = _key_members(composite)
    pairs = [m.key for m in specs]
    if not pairs:
        raise _composite_unresolvable(composite, "composite config declares no members")
    members = _composite_members(
        composite, effective_tenant, await _member_configs_async(db, effective_tenant, pairs), specs=specs
    )
    if not members:
        raise _composite_unresolvable(
            composite, "composite members unresolved (deprecated/nested/invalid provider)"
        )
    channels = (
        await AsyncSQLChannelRegistry(db, SOURCE, cache=_candidate_cache(composite)).get_active_channels(
            effective_tenant, provider=None
        )
    )
    loads = await channel_loads_async(db, effective_tenant)
    return _resolve_members(composite, members, channels, effective_tenant, loads)


def _space_filter(composite: ModelConfigSnapshot, channels: Sequence[ChannelSnapshot]):
    space = composite.embedding_space
    if space is None:
        return None
    if str(space.get("member_ref", "")).startswith("speedbear/") and not any(
        str(ch.id) == space.get("channel_id")
        and ch.source == "platform"
        and not ch.extra.get("revoked")
        for ch in channels
    ):
        raise _composite_unresolvable(composite, "platform binding revoked")
    return lambda model, channel: compatible(space, evidence(model, channel))


def _resolve_members(composite, members, channels, effective_tenant, loads) -> ResolvedWithPlan:
    resolved, chain = resolve_composite_head(
        composite,
        members,
        channels,
        tenant_id=effective_tenant,
        cipher=cipher_from_env(),
        loads=loads,
        accept=_space_filter(composite, channels),
    )
    plan = FailoverPlan(
        entry=composite,
        tenant_id=effective_tenant,
        candidates=tuple(
            FailoverCandidate(
                config=candidate.member,
                channel=candidate.channel,
                model_name=candidate.model_name,
            )
            for candidate in chain
        ),
    )
    return ResolvedWithPlan(resolved=resolved, plan=plan)


async def record_custom_index(db: AsyncSession, winner: FailoverCandidate) -> bool:
    """交付建库结果前复核实际渠道。与改址并发时只允许一方成功。"""
    model = winner.config
    async with db.begin():
        current = await db.get(
            ModelChannel, winner.channel.id, with_for_update={"read": True}, populate_existing=True
        )
        if current is None or _channel_snapshot(current) != winner.channel:
            return False
        member = await db.get(
            ModelConfig, model.model_config_id, with_for_update={"key_share": True},
            populate_existing=True,
        )
        if (
            member is None or not custom_callable(member) or member.type != "embedding"
            or member.custom_channel_id != current.id or member.tenant_id != current.tenant_id
        ):
            return False
        member.custom_indexed = True
    return True


async def confirm_embedding_space(
    db: AsyncSession,
    entry: ModelConfigSnapshot,
    winner: FailoverCandidate,
    dimensions: int,
    *,
    indexing: bool,
) -> dict | None:
    """上游返回后再取短事务。首批竞争者串行检查同一行，普通读不加编辑锁。"""
    actual = evidence(winner.config, winner.channel)
    if actual["dimensions"] not in (None, dimensions):
        return None
    async with db.begin():
        group = await db.get(
            ModelConfig,
            entry.model_config_id,
            populate_existing=True,
            with_for_update=entry.embedding_space is None,
        )
        if (
            group is None
            or not group.is_active
            or group.is_public
            or group.tenant_id != entry.tenant_id
            or group.provider != ModelProvider.COMPOSITE
            or group.type != "embedding"
            or _profile_members(group) != entry.profile.members
        ):
            return None
        config = group.config or {}
        stored = config.get("embedding_space")
        if stored is None and (entry.embedding_space is not None or "embedding_space" in config):
            return None
        if stored is not None and (
            not compatible(stored, actual) or stored["dimensions"] != dimensions
        ):
            return None
        # 等待上游期间可能停用、换址或改变编码。用当前数据复核实际胜出的成员。
        record = indexing and winner.config.custom_channel_id is not None
        current = await db.get(
            ModelChannel, winner.channel.id, populate_existing=True,
            with_for_update={"read": True} if record else None,
        )
        if current is None or not current.is_active or current.tenant_id != entry.tenant_id:
            return None
        channel = _channel_snapshot(current)
        model = winner.config
        member = None
        if model.custom_channel_id is not None:
            stmt = (
                select(ModelConfig)
                .options(joinedload(ModelConfig.model_base))
                .where(ModelConfig.id == model.model_config_id)
                .execution_options(populate_existing=True)
            )
            if record:
                stmt = stmt.with_for_update(of=ModelConfig, key_share=True)
            member = await db.scalar(stmt)
            if (
                member is None
                or member.tenant_id != entry.tenant_id
                or not custom_callable(member)
                or member.custom_channel_id != channel.id
                or member.provider != channel.provider
                or member.type != "embedding"
                or not channel.covers(str(member.name))
                or (member.model_base and member.model_base.is_deprecated)
            ):
                return None
            model = SOURCE.config_snapshot(member)
        if (
            channel.provider != model.provider
            or "revoked" in channel.extra
            or evidence(model, channel) != actual
        ):
            return None
        if stored is None and not config.get("embedding_space_pending") and await asyncio.to_thread(
            has_prior_use, entry.tenant_id, group.id
        ):
            return None
        if record and member is not None:
            member.custom_indexed = True
        if stored is not None:
            return stored
        actual["dimensions"] = dimensions
        updated = {**config, "embedding_space": actual}
        updated.pop("embedding_space_pending", None)
        group.config = updated
        return actual


def _candidate_cache(config: ModelConfigSnapshot) -> ChannelSnapshotCache | None:
    if (
        config.custom_channel_id is not None
        or config.embedding_space is not None
        or any(
            m.model_config_id or m.provider == ModelProvider.SPEEDBEAR
            for m in config.profile.members
        )
    ):
        return None
    return _shared_cache


def _single_candidate_chain(
    config: ModelConfigSnapshot,
    pool: Sequence[ChannelSnapshot],
    loads: dict[uuid.UUID, int] | None = None,
) -> list[ChannelSnapshot]:
    """普通模型候选链（锚点名 = config.name）；speedbear 公共模型走 §10.1.4 platform 匹配。

    探测路径：validate_access=False（inactive/跨租户不在此报错，空链自解释）。
    """
    return ordered_channel_candidates(
        config,
        pool,
        tenant_id=config.tenant_id,
        loads=loads,
        validate_access=False,
    )


def _composite_candidate_chain(
    composite: ModelConfigSnapshot,
    tenant_id: uuid.UUID,
    index: _MemberIndex,
    pool: Sequence[ChannelSnapshot],
    loads: dict[uuid.UUID, int] | None = None,
) -> list[ChannelSnapshot]:
    """组合候选链：成员声明 × 成员内有序渠道链展平，按渠道 id 去重（展示/探测口径）。

    成员集合与运行期一致（弃用成员已剔除，D15④），故可用性探测/详情候选与轮换同源。
    """
    try:
        candidates = composite_candidate_chain(
            composite, _composite_members(composite, tenant_id, index), pool,
            tenant_id=tenant_id, loads=loads, accept=_space_filter(composite, pool),
        )
    except NoAvailableChannelError:
        return []
    return list({candidate.channel.id: candidate.channel for candidate in candidates}.values())


def candidate_channels_sync(
    db: Session,
    config_row: ModelConfig,
    tenant_id: uuid.UUID | None = None,
) -> list[ChannelSnapshot]:
    """单 config 渠道候选探测（脱敏展示 / 可用性 / 启用预检三处共用；不解密、不落库）。

    普通模型 = provider 活跃池 × 覆盖匹配（provider 级 [] 记公共备援）；组合 = 成员声明
    分别匹配后展平。空列表 = 运行期不可解析（组合成员全部不可用同理）。
    """
    if tenant_id is not None and _linked_public(config_row):
        return candidate_channels_batch_sync(db, [config_row], tenant_id)[config_row.id]
    if config_row.custom_channel_id is not None and not custom_callable(config_row):
        return []
    config = SOURCE.config_snapshot(config_row)
    effective_tenant = _normalize_tenant_id(tenant_id) or config.tenant_id
    registry = SyncSQLChannelRegistry(db, SOURCE, cache=_candidate_cache(config))
    loads = channel_loads_sync(db, effective_tenant)
    if config.provider is ModelProvider.COMPOSITE:
        pairs = _member_keys(config)
        if not pairs:
            return []
        pool = registry.get_active_channels(effective_tenant, provider=None)
        index = _member_configs_sync(db, effective_tenant, pairs)
        return _composite_candidate_chain(config, effective_tenant, index, pool, loads)
    pool = registry.get_active_channels(effective_tenant, provider=config.provider)
    return _single_candidate_chain(config, pool, loads)


async def candidate_channels_async(
    db: AsyncSession,
    config_row: ModelConfig,
    tenant_id: uuid.UUID | None = None,
) -> list[ChannelSnapshot]:
    """异步态候选探测（GC#11：async 上下文禁止 sync session）。"""
    if tenant_id is not None:
        config_row = await public_target(db, config_row, tenant_id)
    if config_row.custom_channel_id is not None and not custom_callable(config_row):
        return []
    config = SOURCE.config_snapshot(config_row)
    effective_tenant = _normalize_tenant_id(tenant_id) or config.tenant_id
    registry = AsyncSQLChannelRegistry(db, SOURCE, cache=_candidate_cache(config))
    loads = await channel_loads_async(db, effective_tenant)
    if config.provider is ModelProvider.COMPOSITE:
        pairs = _member_keys(config)
        if not pairs:
            return []
        pool = await registry.get_active_channels(effective_tenant, provider=None)
        index = await _member_configs_async(db, effective_tenant, pairs)
        return _composite_candidate_chain(config, effective_tenant, index, pool, loads)
    pool = await registry.get_active_channels(effective_tenant, provider=config.provider)
    return _single_candidate_chain(config, pool, loads)


def candidate_channels_batch_sync(
    db: Session,
    config_rows: Sequence[ModelConfig],
    tenant_id: uuid.UUID,
    *,
    for_members: bool = False,
) -> dict[uuid.UUID, list[ChannelSnapshot]]:
    """批量候选探测（列表页专用）：固定上限三次查询（全量活跃池 + 成员 config/弃用 pair）。

    普通模型按 provider 在内存匹配（池含全部 provider），组合复用同一成员索引；
    租户语义 = 调用方（effective_tenant），与 resolve_* 的 tenant_id 参数一致。
    """
    if not config_rows:
        return {}
    tenant_id = _normalize_tenant_id(tenant_id)
    ids = [row.id for row in config_rows if _linked_public(row)]
    linked = {key: row for key, row in db.execute(_public_targets(tenant_id, ids))} if ids else {}
    snapshots = {
        row.id: SOURCE.config_snapshot(target) for row in config_rows
        if (target := linked.get(row.id, row)).custom_channel_id is None or custom_callable(target)
    }
    cache = _shared_cache if not for_members and all(
        _candidate_cache(c) is not None for c in snapshots.values()
    ) else None
    pool = SyncSQLChannelRegistry(db, SOURCE, cache=cache).get_active_channels(
        tenant_id, provider=None
    )
    if for_members:
        # 读候选和保存都看最新渠道。与项目 Key 路由一致，来源冲突时不能按名称新绑定。
        pool = [ch for ch in pool if "revoked" not in ch.extra and ch.credential_encrypted]
        ambiguous = set()
        names = {s.name for s in snapshots.values() if s.provider == ModelProvider.SPEEDBEAR}
        for ch in pool:
            if ch.provider == ModelProvider.SPEEDBEAR and ch.source != "platform":
                ambiguous.update(names if ch.is_provider_level else ch.model_names)
        snapshots = {
            key: s for key, s in snapshots.items()
            if s.provider != ModelProvider.SPEEDBEAR or s.custom_channel_id is not None
            or (s.name not in ambiguous and (s.is_public or s.tenant_id == tenant_id))
        }
    loads = channel_loads_sync(db, tenant_id)
    by_id = {channel.id: channel for channel in pool}
    composite_keys: set[MemberKey] = set()
    for config in snapshots.values():
        if config.provider is ModelProvider.COMPOSITE:
            composite_keys.update(_member_keys(config))
    member_index = (
        _member_configs_sync(db, tenant_id, list(composite_keys))
        if composite_keys
        else _MemberIndex(rows={}, deprecated_pairs=frozenset())
    )

    result: dict[uuid.UUID, list[ChannelSnapshot]] = {}
    for row in config_rows:
        config = snapshots.get(row.id)
        if config is None:
            result[row.id] = []
        elif config.custom_channel_id is not None:
            channel = by_id.get(config.custom_channel_id)
            result[row.id] = _single_candidate_chain(config, [channel], loads) if channel else []
        elif config.provider is ModelProvider.COMPOSITE:
            pairs = _member_keys(config)
            result[row.id] = (
                _composite_candidate_chain(config, tenant_id, member_index, pool, loads)
                if pairs
                else []
            )
        else:
            result[row.id] = _single_candidate_chain(config, pool, loads)
    return result


def affected_config_ids(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    provider: str,
    model_names: Sequence[str] | None,
) -> list[uuid.UUID]:
    """渠道变更影响面反查（供写路径失效 Redis 运行时缓存）。

    model_names=None → provider 级渠道，影响该租户该 provider 全部 config；
    非 None → 点名渠道，仅 name ∈ model_names 的 config（保守超集）。
    """
    scope = ModelConfig.tenant_id == tenant_id
    if provider == ModelProvider.SPEEDBEAR:
        # 平台公共模型的运行时缓存以实际调用租户为键。
        scope = scope | ModelConfig.is_public.is_(True)
    stmt = select(ModelConfig.id).where(scope, ModelConfig.provider == provider)
    if model_names is not None:
        stmt = stmt.where(ModelConfig.name.in_(list(model_names)))
    return list(db.execute(stmt).scalars().all())


__all__ = [
    "SOURCE",
    "ResolvedWithPlan",
    "affected_config_ids",
    "apply_channel_invalidation",
    "broadcast_channel_invalidation",
    "candidate_channels_async",
    "candidate_channels_batch_sync",
    "candidate_channels_sync",
    "channel_invalidation_channel",
    "invalidate_channel_cache",
    "notify_channel_change",
    "parse_members",
    "resolve_composite_async",
    "resolve_composite_plan_async",
    "resolve_composite_plan_sync",
    "resolve_composite_sync",
    "resolve_config_async",
    "resolve_config_plan_async",
    "resolve_config_plan_sync",
    "resolve_config_sync",
    "run_channel_invalidation_listener",
    "to_profile",
]
