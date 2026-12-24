"""租户迁移和模型服务读端使用同一份租户配置指纹。"""

import asyncio
import hashlib
import json
from collections.abc import Generator
from contextlib import contextmanager
from uuid import UUID

from redbear_model.bindings import client
from redbear_model.bindings import model as bindings
from redbear_model.bindings.contracts import Query
from redis.asyncio import Redis
from sqlalchemy import Connection, select, text
from sqlalchemy.orm import Session, joinedload

from ..db import DatabaseManager
from ..errors import BizCode, BusinessException
from ..infrastructure.redis_cache import invalidate_runtime_model_info_batch
from ..models.models_model import ModelChannel, ModelConfig

# 管理请求和 HTTP/gRPC 推理都在服务进程的同一事件循环入场和退出。
_paused: set[UUID] = set()
_active: dict[UUID, int] = {}
_draining: dict[UUID, asyncio.Event] = {}


@contextmanager
def request_scope(tenant: UUID) -> Generator[None]:
    if tenant in _paused:
        raise BusinessException("租户模型切换中，请稍后重试", BizCode.SERVICE_UNAVAILABLE)
    _active[tenant] = _active.get(tenant, 0) + 1
    try:
        yield
    except client.Rejected as exc:
        raise BusinessException(str(exc), BizCode.STATE_CONFLICT) from exc
    except client.Unavailable as exc:
        raise BusinessException("引用服务不可用，请稍后重试", BizCode.SERVICE_UNAVAILABLE) from exc
    finally:
        _active[tenant] -= 1
        if not _active[tenant]:
            del _active[tenant]
            if tenant in _draining:
                _draining[tenant].set()


async def pause(tenant: UUID) -> None:
    _paused.add(tenant)
    if tenant in _active:
        event = _draining[tenant] = asyncio.Event()
        try:
            await event.wait()
        finally:
            del _draining[tenant]


def resume(tenant: UUID) -> None:
    _paused.discard(tenant)


def _migrated(db: Session, tenant: UUID) -> bool:
    if not db.scalar(text("SELECT to_regclass('custom_model_migrations')")):
        return False
    return bool(db.scalar(
        text("SELECT migrated FROM custom_model_migrations WHERE tenant_id=:tenant"),
        {"tenant": tenant},
    ))


def maintenance_mode(db: Session, tenant: UUID, has_legacy: bool) -> str:
    """无存量自备数据或已经整租户切换时使用连接入口。"""
    return "legacy" if has_legacy and not _migrated(db, tenant) else "connection"


def require_legacy_entry(db: Session, tenant: UUID) -> None:
    """在网络验证前拦截。保存时在同一事务内复核切换状态。"""
    if _migrated(db, tenant):
        raise BusinessException("请通过专用连接维护自备模型", BizCode.STATE_CONFLICT)


def catalog(db: Connection, tenant: UUID) -> dict[str, dict[str, dict]]:
    result = {}
    for table, scope in (
        ("model_channels", "m.source <> 'platform'"),
        (
            "model_configs",
            """NOT m.is_public AND NOT (
            m.provider = 'speedbear' AND m.channel_id IS NULL AND (
                m.model_id IS NOT NULL OR m.config->>'upstream_model_id' IS NOT NULL
            ))""",
        ),
    ):
        rows = db.scalars(
            text(f"SELECT to_jsonb(m) FROM {table} m WHERE m.tenant_id = :tenant AND {scope}"),
            {"tenant": tenant},
        )
        result[table] = {row["id"]: row for row in rows}
    return result


def catalog_version(rows: dict) -> str:
    return hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def routes_match(session: Session, tenant: UUID, routes: dict) -> bool:
    """提交前和每个副本恢复前，均从实际读端复核单选归属和分组成员顺序。"""
    from .channel_registry import SOURCE, candidate_channels_batch_sync

    owners, groups = routes["owners"], routes["groups"]
    ids = [UUID(k) for k in owners.keys() | groups.keys()]
    models = session.scalars(
        select(ModelConfig)
        .options(joinedload(ModelConfig.model_base))
        .where(ModelConfig.id.in_(ids))
    ).all()
    if len(models) != len(ids):
        return False
    # 旧业务引用没有重新保存，切换时仍需复核完整的引用集合。
    refs = bindings.references(session, Query(tenant_id=tenant, model_ids=ids)).bindings
    local = {
        model.id: SOURCE.config_snapshot(model).profile
        for model in models
        if model.custom_channel_id is not None and owners[str(model.id)]
    }
    for ref in refs:
        target = local.get(ref.model_id)
        if str(ref.model_id) in owners and (
            owners[str(ref.model_id)] is None
            or (
                target is not None
                and (
                    ref.modality not in target.input_modalities
                    or not set(ref.features).issubset(target.features)
                    or ref.family != target.type
                )
            )
        ):
            return False
    chains = candidate_channels_batch_sync(session, models, tenant)
    platform = None
    if any("platform" in members for members in groups.values()):
        platform = session.scalar(
            select(ModelChannel.id).where(
                ModelChannel.tenant_id == tenant,
                ModelChannel.source == "platform",
                ModelChannel.provider == "speedbear",
                ModelChannel.is_active,
                ~ModelChannel.extra.has_key("revoked"),
            )
        )
    for model in models:
        mid = str(model.id)
        if mid in groups:
            members = [
                str(m.model_config_id) if m.model_config_id else "platform"
                for m in SOURCE.config_snapshot(model).profile.members
            ]
            if members != groups[mid]:
                return False
            expected = []
            for member in members:
                if member == "platform" and platform is None:
                    break  # 原平台绑定缺失时必须在该处停止。
                expected.append(str(platform) if member == "platform" else owners[member])
        else:
            expected = [owners[mid]] if owners[mid] else []
        if [str(c.id) for c in chains[model.id]] != list(dict.fromkeys(expected)):
            return False
    return True


def restore_pending(database: DatabaseManager) -> None:
    """重启期间也要保留尚未完成读端核对的暂停状态。"""
    with database.sync_session() as db:
        if db.scalar(text("SELECT to_regclass('custom_model_migrations')")):
            _paused.update(
                db.scalars(text("SELECT tenant_id FROM custom_model_migrations WHERE pending"))
            )


def _refresh(database: DatabaseManager, tenant: UUID) -> bool:
    from .channel_registry import invalidate_channel_cache
    from .channel_service import cipher_from_env

    with database.sync_session() as session:
        state = (
            session.execute(
                text("""
            SELECT * FROM custom_model_migrations WHERE tenant_id=:tenant AND pending
        """),
                {"tenant": tenant},
            )
            .mappings()
            .one()
        )
        snapshot = json.loads(
            cipher_from_env().decrypt(
                state["snapshot"], aad=f"custom-model:{tenant}:{state['preview_version']}"
            )
        )
        rows = catalog(session.connection(), tenant)
        if catalog_version(rows) != snapshot["after" if state["migrated"] else "before"]:
            return False
        invalidate_runtime_model_info_batch([*rows["model_configs"], *snapshot["public"]], tenant)
        if not invalidate_channel_cache(tenant):
            return False
        return not state["migrated"] or routes_match(session, tenant, snapshot["routes"])


def _pending(database: DatabaseManager, tenant: UUID) -> bool:
    with database.sync_session() as db:
        return bool(
            db.scalar(
                text("SELECT pending FROM custom_model_migrations WHERE tenant_id=:tenant"),
                {"tenant": tenant},
            )
        )


async def handle_cutover(
    data: dict, database: DatabaseManager, instance: str, redis: Redis
) -> None:
    tenant = UUID(data["tenant_id"])
    key = f"model:cutover:{UUID(data['request'])}"
    phase = data["cutover"]
    if phase == "pause":
        await pause(tenant)
    elif phase == "refresh":
        if tenant not in _paused or not await asyncio.to_thread(_refresh, database, tenant):
            return
    elif phase == "resume":
        if await asyncio.to_thread(_pending, database, tenant):
            return
        resume(tenant)
    else:
        return
    await redis.execute_command("RPUSH", key, instance)
    await redis.expire(key, 120)
