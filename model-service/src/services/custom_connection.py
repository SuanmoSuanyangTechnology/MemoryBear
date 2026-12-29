"""按连接创建和批量读取租户自备模型。"""

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from uuid import UUID

import httpx
from anyio import from_thread
from pydantic import ValidationError
from redbear_model.bindings.model import groups as binding_groups
from redbear_model.crypto import credential_sha256
from redbear_model.providers.dashscope import DASHSCOPE_API_BASES, DASHSCOPE_COMPATIBLE_BASE
from redbear_model.runtime.custom_http import InvalidTarget
from sqlalchemy import ColumnElement, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, defer

from ..api.dependencies import Principal
from ..config import current_settings
from ..errors import BizCode, BusinessException, I18nException
from ..infrastructure.model_provider_config import get_default_provider_api_base
from ..infrastructure.redis_cache import (
    invalidate_runtime_model_info_batch,
    invalidate_workspace_model_options,
)
from ..models.models_model import LLM_FAMILY_TYPES, ModelChannel, ModelConfig, ModelProvider
from ..schemas.custom_connection import (
    ConnectionTarget,
    CreateConnection,
    CustomModel,
    DiscoverModels,
    EditConnection,
    EditModel,
    ModelDeclaration,
)
from ..utils.datetime_utils import utcnow_naive
from .channel_registry import (
    affected_config_ids,
    has_manual_channel_dependency,
    notify_channel_change,
    supports_custom_profile,
)
from .channel_service import ChannelService
from .custom_references import check_references
from .model_impact_service import collect_model_impact
from .model_profile_view import custom_outputs, normalize_type


def _connection_api_base(channel: ModelChannel) -> str | None:
    """历史渠道只回显可用于连接的默认 URL，保留库中跟随供应商默认值的语义。"""
    if channel.source != "manual" or channel.api_base:
        return channel.api_base
    default = get_default_provider_api_base(channel.provider)
    if default is None:
        return None
    try:
        return ConnectionTarget(protocol="openai", api_base=default).api_base
    except ValidationError:
        # Bedrock 的默认值是区域，不能作为 HTTP 地址提交。
        return None


def _same_api_base(channel: ModelChannel, api_base: str) -> bool:
    current = _connection_api_base(channel)
    return current is not None and api_base == current.rstrip("/")


def _view(channel: ModelChannel, models: list[ModelConfig]) -> dict:
    names = channel.model_names
    order = {name: i for i, name in enumerate(names)}
    # 通用渠道没有点名顺序，列表与编辑回显按配置 ID 保持一致。
    models.sort(key=lambda model: (order.get(model.name, len(order)), model.id))
    return {
        "connection_id": channel.id,
        "connection_name": channel.connection_name,
        "api_base": _connection_api_base(channel),
        "provider": channel.provider,
        "source": channel.source,
        # 旧连接仅对外展示兼容协议，运行时仍按原供应商和实际地址调用。
        "protocol": "openai" if channel.source == "manual" else channel.protocol,
        "credential_masked": channel.credential_masked,
        "version": channel.updated_at,
        "is_active": channel.is_active,
        "models": [
            {
                "model_config_id": model.id,
                "model_id": model.model_id,
                "upstream_model_id": model.name,
                "display_name": model.display_name or model.name,
                "logo": model.logo,
                "description": model.description,
                "type": normalize_type(model.type),
                "input_modalities": model.input_modalities,
                "output_modalities": custom_outputs(model),
                "features": model.features,
                "capability": model.capability,
                "is_active": model.is_active,
            }
            for model in models
        ],
    }


def list_connections(db: Session, tenant_id: UUID) -> dict:
    # 停用的旧 Key 和私有配置也要维护。单行子查询让没有连接的租户也能取到标志。
    legacy_keys = select(ModelChannel.id).where(
        ModelChannel.tenant_id == tenant_id,
        ModelChannel.source.not_in(("custom", "platform")),
    )
    legacy_models = select(ModelConfig.id).where(
        ModelConfig.tenant_id == tenant_id,
        ModelConfig.is_public.is_(False),
        ModelConfig.custom_channel_id.is_(None),
        ModelConfig.custom_removed_at.is_(None),
        ModelConfig.provider != "composite",
        (ModelConfig.provider != "speedbear")
        | (
            ModelConfig.model_id.is_(None)
            & ModelConfig.config["upstream_model_id"].as_string().is_(None)
        ),
    )
    inventory = select((legacy_keys.exists() | legacy_models.exists()).label("legacy")).subquery()
    rows = db.execute(
        select(inventory.c.legacy, ModelChannel)
        .select_from(inventory)
        .outerjoin(
            ModelChannel,
            (ModelChannel.tenant_id == tenant_id)
            & ModelChannel.source.in_(("custom", "manual")),
        )
        .options(
            defer(ModelChannel.credential_encrypted),
            defer(ModelChannel.credential_sha256),
        )
        .order_by(ModelChannel.created_at, ModelChannel.id)
    ).all()
    channels = [channel for _, channel in rows if channel is not None]
    grouped = defaultdict(list)
    models = db.scalars(
        select(ModelConfig).where(
            ModelConfig.tenant_id == tenant_id,
            ModelConfig.custom_channel_id.in_([channel.id for channel in channels]),
            ModelConfig.custom_removed_at.is_(None),
        )
    )
    for model in models:
        grouped[model.custom_channel_id].append(model)
    return {
        "maintenance_mode": "legacy" if rows[0].legacy else "connection",
        "connection_count": len(channels),
        "model_count": sum(map(len, grouped.values())),
        "connections": [_view(channel, grouped[channel.id]) for channel in channels],
    }


def _custom_provider(api_base: str | None) -> ModelProvider:
    # 请求地址已经过 ConnectionTarget 规范化，仅识别完整的官方根地址。
    return ModelProvider.DASHSCOPE if api_base in DASHSCOPE_API_BASES else ModelProvider.OPENAI


def _insert_channel(
    db: Session,
    tenant_id: UUID,
    actor_id: UUID,
    body: CreateConnection,
) -> ModelChannel:
    provider = _custom_provider(body.api_base)
    service = ChannelService(db)
    encrypted, fingerprint, masked = service.protect(
        provider, tenant_id, body.api_key.get_secret_value()
    )
    statement = (
        insert(ModelChannel)
        .values(
            tenant_id=tenant_id,
            created_by=actor_id,
            provider=provider,
            source="custom",
            protocol=body.protocol,
            api_base=body.api_base,
            credential_encrypted=encrypted,
            credential_sha256=fingerprint,
            credential_masked=masked,
            model_names=[],
            extra={"connection_name": body.connection_name, "embedding_input": "text"},
            is_active=body.is_active,
        )
        .on_conflict_do_nothing(constraint="uq_channel_credential")
        .returning(ModelChannel)
    )
    channel = db.scalar(statement)
    if channel is None:
        existing = service.get_by_credential(
            provider=provider,
            tenant_id=tenant_id,
            api_base=body.api_base,
            credential_sha256=fingerprint,
        )
        raise BusinessException(
            "该地址和凭据已有连接",
            BizCode.RESOURCE_ALREADY_EXISTS,
            context={"connection_id": str(existing.id)} if existing is not None else None,
        )
    return channel


def _editable_channel(protocol: str = "openai") -> ColumnElement[bool]:
    custom = (ModelChannel.source == "custom") & (ModelChannel.protocol == protocol)
    manual = (ModelChannel.source == "manual") & ModelChannel.protocol.is_(None)
    return custom | manual


def _lock_channel(
    db: Session,
    tenant_id: UUID,
    connection_id: UUID,
    version: datetime | None,
    *,
    source: str = "custom",
) -> ModelChannel:
    channel = db.scalar(
        select(ModelChannel)
        .where(
            ModelChannel.id == connection_id,
            ModelChannel.tenant_id == tenant_id,
            ModelChannel.source == source,
            _editable_channel(),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if channel is None:
        raise BusinessException("连接不存在", BizCode.NOT_FOUND)
    if version is not None and channel.updated_at != version:
        raise BusinessException("连接已更新，请刷新后重试", BizCode.STATE_CONFLICT)
    return channel


def _advance_version(channel: ModelChannel) -> None:
    # 在最后一次修改后统一赋值，避免中间 flush 后 ORM 的 onupdate 令版本倒退。
    channel.updated_at = max(utcnow_naive(), channel.updated_at + timedelta(microseconds=1))


def bind_catalog_model(db: Session, model: ModelConfig, connection_id: UUID) -> None:
    """目录能力和初始启停由广场决定，仅追加到同租户、同供应商的兼容连接。"""
    channel = _lock_channel(db, model.tenant_id, connection_id, None)
    if (
        not channel.is_active or "revoked" in (channel.extra or {})
        or not channel.credential_encrypted
        or not channel.api_base
        or channel.provider != model.provider or not supports_custom_profile(model)
        or (
            channel.provider == ModelProvider.DASHSCOPE
            and model.type not in LLM_FAMILY_TYPES
            and channel.api_base not in DASHSCOPE_API_BASES
        )
    ):
        raise BusinessException("连接不可用或不支持该目录模型", BizCode.INVALID_PARAMETER)
    if model.name.strip().lower() in {name.strip().lower() for name in channel.model_names}:
        raise BusinessException("连接已包含该模型", BizCode.DUPLICATE_NAME)
    model.custom_channel_id = channel.id
    channel.model_names = [*channel.model_names, model.name]
    _advance_version(channel)


def _declaration(item: ModelDeclaration) -> dict:
    return {
        "type": item.type,
        "is_active": item.is_active,
        "input_modalities": list(dict.fromkeys(item.input_modalities)),
        "output_modalities": []
        if item.type in ("embedding", "rerank")
        else list(dict.fromkeys(item.output_modalities)),
        "features": list(dict.fromkeys(item.features)),
        "capability": item.capability,
    }


def _add_models(
    db: Session, channel: ModelChannel, items: list[CustomModel], existing: list[ModelConfig]
) -> list[ModelConfig]:
    # 手动渠道的覆盖清单可能为空或含未绑定名称，按实际配置去重。
    seen = {model.name.strip().lower() for model in existing}
    models = []
    for item in items:
        key = item.upstream_model_id.lower()
        if key in seen:
            continue
        seen.add(key)
        models.append(
            ModelConfig(
                tenant_id=channel.tenant_id,
                custom_channel_id=channel.id,
                is_legacy_channel=channel.source == "manual",
                provider=channel.provider,
                name=item.upstream_model_id,
                display_name=item.display_name or item.upstream_name or item.upstream_model_id,
                **_declaration(item),
            )
        )
    db.add_all(models)
    return models


def create_connection(
    db: Session, tenant_id: UUID, actor_id: UUID, body: CreateConnection, client: httpx.AsyncClient
) -> dict:
    _validate_save(
        client, body.api_base, body.api_key.get_secret_value(),
        [item.upstream_model_id for item in body.models],
    )
    with db.begin():
        channel = _insert_channel(db, tenant_id, actor_id, body)
        models = _add_models(db, channel, body.models, [])
        channel.model_names = [m.name for m in models]
        db.flush()
        result = _view(channel, models)
    invalidate_workspace_model_options([tenant_id])
    notify_channel_change(tenant_id, result["provider"])
    return result


def _prepare_model_edit(model: ModelConfig, body: EditModel) -> dict:
    updates = body.model_dump(exclude_unset=True, exclude={"version"})
    if updates.keys() - {"display_name", "is_active"}:
        if model.model_id is not None:
            raise BusinessException("目录模型不能修改能力声明", BizCode.INVALID_PARAMETER)
        keys = ("input_modalities", "output_modalities", "features")
        before = {key: getattr(model, key) for key in keys}
        before.update(type=normalize_type(model.type), is_active=model.is_active)
        # 迁入的只思考特性不在可写枚举中，校验可编辑部分后再合并。
        hidden = "thinking_only" in before["features"]
        if hidden:
            before["features"] = [f for f in before["features"] if f != "thinking_only"]
        try:
            declaration = ModelDeclaration(**{**before, **updates})
        except ValidationError as exc:
            raise BusinessException("无法核实原模型声明", BizCode.STATE_CONFLICT) from exc
        updates.update(_declaration(declaration))
        if hidden:
            updates["features"] = (
                [*updates["features"], "thinking_only"]
                if "features" in body.model_fields_set else model.features
            )
    return updates


def _apply_model_edit(model: ModelConfig, updates: dict) -> None:
    for field, value in updates.items():
        setattr(model, field, value)


def _prepare_connection_edit(
    channel: ModelChannel, models: list[ModelConfig], body: EditConnection
) -> dict:
    key = body.api_key.get_secret_value() if body.api_key is not None else None
    if key is None and not channel.credential_encrypted:
        raise BusinessException("请补录 API Key", BizCode.INVALID_PARAMETER)
    rotate = key is not None and (
        not channel.credential_encrypted or credential_sha256(key) != channel.credential_sha256
    )
    move = body.api_base is not None and not _same_api_base(channel, body.api_base)
    provider = channel.provider
    # 只重判通用连接和已识别的百炼连接，保留历史中转渠道的供应商。
    if channel.source == "custom" and (
        provider == ModelProvider.OPENAI
        or (provider == ModelProvider.DASHSCOPE and channel.api_base in DASHSCOPE_API_BASES)
    ):
        final_base = body.api_base if body.api_base is not None else channel.api_base
        provider = _custom_provider(final_base)
    wanted = {i.upstream_model_id.lower() for i in body.models} if body.models is not None else None
    removed_ids = {
        m.id for m in models if wanted is not None and m.name.strip().lower() not in wanted
    }
    if provider != channel.provider and any(
        m.model_id is not None and m.id not in removed_ids for m in models
    ):
        raise BusinessException("请先移除原供应商的目录模型再切换供应商", BizCode.RESOURCE_IN_USE)
    all_members = move or rotate or provider != channel.provider or (
        channel.source == "manual" and channel.is_active and body.is_active is False
    )
    return {
        "key": key,
        "rotate": rotate,
        "move": move,
        "provider": provider,
        "removed_ids": removed_ids,
        "check_ids": [m.id for m in models if all_members or m.id in removed_ids],
    }


def _apply_connection_edit(
    db: Session, principal: Principal, channel: ModelChannel, body: EditConnection, plan: dict
) -> None:
    if plan["move"]:
        channel.api_base = body.api_base
    if plan["rotate"] or plan["provider"] != channel.provider:
        service = ChannelService(db)
        # 密文绑定供应商和租户。切换前用原供应商解密，再按新供应商加密。
        key = plan["key"] if plan["key"] is not None else service.reveal(channel)
        channel.provider = plan["provider"]
        (channel.credential_encrypted, channel.credential_sha256, channel.credential_masked) = (
            service.protect(channel.provider, principal.tenant_id, key)
        )
    if body.connection_name is not None:
        channel.extra = {**channel.extra, "connection_name": body.connection_name}
    if body.is_active is not None:
        channel.is_active = body.is_active


def _update_coverage(
    channel: ModelChannel,
    members: list[ModelConfig],
    removed: list[ModelConfig],
    items: list[CustomModel] | None,
) -> None:
    if channel.source == "custom" and items is not None:
        by_name = {m.name.strip().lower(): m.name for m in members}
        channel.model_names = list(
            dict.fromkeys(by_name[i.upstream_model_id.lower()] for i in items)
        )
        return
    # 手动渠道的空清单代表通用覆盖，点名清单也可能包含其他旧入口登记的名称。
    if not channel.model_names:
        return
    retained = {m.name for m in members}
    removed_names = {m.name for m in removed} - retained
    names = [n for n in channel.model_names if n not in removed_names]
    if items is not None:
        covered = set(names)
        names.extend(dict.fromkeys(m.name for m in members if m.name not in covered))
    # 删掉最后一个绑定也不能把点名渠道提升为通用渠道。
    if names or channel.source == "custom":
        channel.model_names = names


def _manual_history(db: Session, channel: ModelChannel, *, lock: bool) -> list[UUID]:
    # 已移除的配置仍保留原渠道 ID，需用这些 ID 反查业务引用。
    query = (
        select(ModelConfig.id, ModelConfig.custom_removed_at)
        .where(ModelConfig.tenant_id == channel.tenant_id, ModelConfig.channel_id == channel.id)
        .order_by(ModelConfig.id)
    )
    if lock:
        query = query.with_for_update()
    ids = []
    for model_id, removed_at in db.execute(query):
        if removed_at is None:
            raise BusinessException("请先移除渠道绑定的模型", BizCode.RESOURCE_IN_USE)
        ids.append(model_id)
    return ids


def _delete_manual_connection(db: Session, principal: Principal, channel: ModelChannel) -> dict:
    tenant = principal.tenant_id
    channel_id, version = channel.id, channel.updated_at
    ids = _manual_history(db, channel, lock=False)
    db.rollback()
    if ids:
        check_references(db, principal, ids)
        impact = collect_model_impact(db, ids, tenant_id=tenant)
        db.rollback()
        if impact["total"]:
            raise BusinessException("请先解除模型引用", BizCode.RESOURCE_IN_USE)

    with db.begin():
        channel = _lock_channel(db, tenant, channel_id, version, source="manual")
        if _manual_history(db, channel, lock=True) != ids:
            raise BusinessException("连接已更新，请刷新后重试", BizCode.STATE_CONFLICT)
        if has_manual_channel_dependency(db, channel, set(ids)):
            raise I18nException(
                "errors.api.manual_channel_in_use",
                status_code=409,
                biz_code=BizCode.RESOURCE_IN_USE,
            )
        provider = channel.provider
        affected = affected_config_ids(
            db, tenant_id=tenant, provider=provider, model_names=channel.model_names or None
        )
        db.delete(channel)
    notify_channel_change(tenant, provider)
    invalidate_runtime_model_info_batch(affected, tenant)
    invalidate_workspace_model_options([tenant])
    return {}


def maintain(
    db: Session,
    principal: Principal,
    target: UUID,
    body: EditModel | EditConnection,
    *,
    client: httpx.AsyncClient | None = None,
    delete: bool = False,
) -> dict:
    tenant = principal.tenant_id
    connection = body if isinstance(body, EditConnection) else None
    try:
        # Read-only snapshot first; never hold a transaction across remote checks.
        if connection is not None:
            channel = db.scalar(
                select(ModelChannel).where(
                    ModelChannel.id == target,
                    ModelChannel.tenant_id == tenant,
                    _editable_channel(),
                )
            )
            if channel is None:
                raise BusinessException("连接不存在", BizCode.NOT_FOUND)
            if body.version is not None and channel.updated_at != body.version:
                raise BusinessException("连接已更新，请刷新后重试", BizCode.STATE_CONFLICT)
            if delete and channel.source == "manual":
                return _delete_manual_connection(db, principal, channel)
            snapshot_models = list(
                db.scalars(
                    select(ModelConfig)
                    .where(
                        ModelConfig.tenant_id == tenant,
                        ModelConfig.custom_channel_id == channel.id,
                        ModelConfig.custom_removed_at.is_(None),
                    )
                    .order_by(ModelConfig.id)
                )
            )
            snapshot_version = channel.updated_at
            if delete:
                check_ids = [m.id for m in snapshot_models]
            else:
                plan = _prepare_connection_edit(channel, snapshot_models, connection)
                check_ids = plan["check_ids"]
        else:
            snapshot_model = db.scalar(
                select(ModelConfig).where(
                    ModelConfig.id == target,
                    ModelConfig.tenant_id == tenant,
                    ModelConfig.custom_removed_at.is_(None),
                )
            )
            if snapshot_model is None or snapshot_model.custom_channel_id is None:
                raise BusinessException("模型不存在", BizCode.NOT_FOUND)
            channel = db.scalar(
                select(ModelChannel).where(
                    ModelChannel.id == snapshot_model.custom_channel_id,
                    ModelChannel.tenant_id == tenant,
                    _editable_channel(),
                )
            )
            if channel is None:
                raise BusinessException("模型不存在", BizCode.NOT_FOUND)
            if body.version is not None and channel.updated_at != body.version:
                raise BusinessException("连接已更新，请刷新后重试", BizCode.STATE_CONFLICT)
            snapshot_version = channel.updated_at
            check_ids = [snapshot_model.id] if delete else []
            if not delete:
                model_updates = _prepare_model_edit(snapshot_model, body)
            snapshot_models = [snapshot_model]
        channel_id, source = channel.id, channel.source
        manual = source == "manual"
        # 删除和单独停用不依赖上游可用性。其余编辑校验最终保留的模型。
        validate = not delete and not (
            body.model_fields_set == {"version", "is_active"} and body.is_active is False
        )
        if validate:
            base = (
                connection.api_base if connection is not None and plan["move"]
                else _connection_api_base(channel)
            )
            names = (
                [item.upstream_model_id for item in connection.models]
                if connection is not None and connection.models is not None
                else [m.name for m in snapshot_models]
            )
            key = plan["key"] if connection is not None else None
            if key is None:
                if not channel.credential_encrypted:
                    raise BusinessException("请补录 API Key", BizCode.INVALID_PARAMETER)
                key = ChannelService(db).reveal(channel)
        pairs = []
        if manual and check_ids:
            checked = set(check_ids)
            pairs = [(m.provider, m.name) for m in snapshot_models if m.id in checked]
        db.rollback()
        if check_ids:
            check_references(db, principal, check_ids)
            if pairs:
                # 旧分组还会按供应商和模型名引用成员，沿用旧入口的影响检查。
                impact = collect_model_impact(db, check_ids, pairs, tenant_id=tenant)
                db.rollback()
                if impact["total"]:
                    raise BusinessException("请先解除模型引用", BizCode.RESOURCE_IN_USE)

        if validate:
            assert client is not None
            _validate_save(client, base, key, names, manual=manual)

        with db.begin():
            channel = _lock_channel(db, tenant, channel_id, body.version, source=source)
            if channel.updated_at != snapshot_version:
                raise BusinessException("连接已更新，请刷新后重试", BizCode.STATE_CONFLICT)
            provider = channel.provider
            original_names = channel.model_names
            routing_changed = False
            # 维护不改主键，NO KEY UPDATE 兼容已持有的 KEY SHARE。
            models = list(
                db.scalars(
                    select(ModelConfig)
                    .where(
                        ModelConfig.tenant_id == tenant,
                        ModelConfig.custom_channel_id == channel.id,
                        ModelConfig.custom_removed_at.is_(None),
                    )
                    .order_by(ModelConfig.id)
                    .with_for_update(key_share=True)
                    .execution_options(populate_existing=True)
                )
            )
            if isinstance(body, EditModel):
                model = next((m for m in models if m.id == target), None)
                if model is None:
                    raise BusinessException("模型不存在", BizCode.NOT_FOUND)
                if not delete:
                    _apply_model_edit(model, model_updates)
                removed = [model] if delete else []
            else:
                if delete:
                    removed = models
                else:
                    locked_plan = _prepare_connection_edit(channel, models, body)
                    if locked_plan["check_ids"] != check_ids:
                        raise BusinessException("连接已更新，请刷新后重试", BizCode.STATE_CONFLICT)
                    routing_changed = (
                        locked_plan["move"] or locked_plan["rotate"]
                        or (body.is_active is not None and channel.is_active != body.is_active)
                    )
                    _apply_connection_edit(db, principal, channel, body, locked_plan)
                    removed = [m for m in models if m.id in locked_plan["removed_ids"]]
            _advance_version(channel)
            for member in removed:
                member.custom_removed_at = channel.updated_at
                member.is_active = False
            keep = [m for m in models if m.custom_removed_at is None]
            new_provider = channel.provider
            if new_provider != provider:
                for member in keep:
                    member.provider = new_provider
            changed = {m.id for m in models}
            if delete and connection is not None:
                db.delete(channel)
                result = {}
            else:
                items = connection.models if connection is not None else None
                if items is not None:
                    keep.extend(_add_models(db, channel, items, keep))
                if items is not None or removed:
                    _update_coverage(channel, keep, removed, items)
                db.flush()
                result = _view(channel, keep)
            if manual and (routing_changed or original_names != channel.model_names):
                # 旧入口还会按供应商和名称选路，变更前后的覆盖范围均需失效。
                names = set(original_names).union(channel.model_names)
                changed.update(
                    affected_config_ids(
                        db, tenant_id=tenant, provider=provider, model_names=list(names) or None
                    )
                )
            groups = [
                gid for gid, members in binding_groups(db, tenant).items()
                if any(member.model_id in changed for member in members)
            ] if changed else []
            if new_provider != provider and groups:
                raise BusinessException("请先解除模型分组引用", BizCode.RESOURCE_IN_USE)
    except IntegrityError as exc:
        if (
            getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            == "uq_channel_credential"
        ):
            raise BusinessException(
                "该地址和凭据已有连接", BizCode.RESOURCE_ALREADY_EXISTS
            ) from exc
        raise
    notify_channel_change(tenant, provider)
    if new_provider != provider:
        notify_channel_change(tenant, new_provider)
    invalidate_workspace_model_options([tenant])
    invalidate_runtime_model_info_batch([*changed, *groups], tenant)
    return result


async def discover_models(
    db: AsyncSession,
    tenant_id: UUID,
    body: DiscoverModels,
    client: httpx.AsyncClient,
    *,
    require_edit: Callable[[], Awaitable[None]],
) -> dict:
    key = body.api_key.get_secret_value() if body.api_key is not None else None
    channel = None
    if body.connection_id is not None:
        channel = await db.scalar(
            select(ModelChannel).where(
                ModelChannel.id == body.connection_id,
                ModelChannel.tenant_id == tenant_id,
                _editable_channel(body.protocol),
            )
        )
        if channel is None:
            raise BusinessException("连接不存在", BizCode.NOT_FOUND)
        if key is None and channel.credential_encrypted:
            # 只有可编辑连接的用户才能将已存密钥用于尚未保存的新地址。
            if not _same_api_base(channel, body.api_base):
                await require_edit()
            key = ChannelService(db.sync_session).reveal(channel)
    if key is None:
        raise BusinessException("请填写 API Key", BizCode.INVALID_PARAMETER)
    manual = channel is not None and channel.source == "manual"
    await db.rollback()  # 释放权限和连接读取占用的会话，再访问上游
    return await _fetch_models(client, body.api_base, key, manual)


def _validate_save(
    client: httpx.AsyncClient, base: str | None, key: str, names: list[str], *, manual: bool = False
) -> None:
    if not base:
        raise I18nException(
            "errors.api.connection_unavailable", biz_code=BizCode.MODEL_CONFIG_INVALID
        )
    # 管理接口运行在 FastAPI 工作线程，复用主事件循环上的受限出站客户端。
    result = from_thread.run(_fetch_models, client, base.rstrip("/"), key, manual)
    reason = result["reason"]
    if reason not in (None, "empty"):
        if reason not in ("authentication_failed", "forbidden", "timeout"):
            reason = "unavailable"
        raise I18nException(
            f"errors.api.connection_{reason}", biz_code=BizCode.MODEL_CONFIG_INVALID
        )
    available = {item["upstream_model_id"].lower() for item in result["models"]}
    missing = [name for name in dict.fromkeys(names) if name.strip().lower() not in available]
    if missing:
        raise I18nException(
            "errors.api.connection_missing", biz_code=BizCode.MODEL_CONFIG_INVALID,
            models=", ".join(name if key not in name else "***" for name in missing[:5]),
        )


async def _fetch_models(client: httpx.AsyncClient, base: str, key: str, manual: bool) -> dict:
    if not manual and base in DASHSCOPE_API_BASES:
        base = DASHSCOPE_COMPATIBLE_BASE
    try:
        async with asyncio.timeout(current_settings().model_validation_connect_timeout):
            return await _read_pages(client, base, key)
    except InvalidTarget as exc:
        raise BusinessException("不允许的目标地址", BizCode.INVALID_PARAMETER) from exc
    except (TimeoutError, httpx.TimeoutException):
        return {"models": [], "reason": "timeout"}
    except (httpx.HTTPError, ValueError):
        return {"models": [], "reason": "upstream_error"}


async def _read_pages(client: httpx.AsyncClient, base: str, key: str) -> dict:
    models = {}
    params = {}
    for _ in range(10):
        response = await client.get(
            base + "/models",
            params=params,
            headers={"Authorization": "Bearer " + key},
        )
        if not response.is_success:
            reasons = {401: "authentication_failed", 403: "forbidden"}
            reason = (
                "redirect"
                if response.is_redirect
                else reasons.get(response.status_code, "upstream_error")
            )
            return {"models": [], "reason": reason}
        page = response.json()
        if (
            not isinstance(page, dict) or page.get("error")
            or not isinstance(page.get("data"), list)
            or not isinstance(page.get("has_more", False), bool)
        ):
            raise ValueError("Invalid model list")
        for item in page["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            name = item["id"].strip()
            if not name or len(name) > 255 or key in name:
                continue
            owner = item.get("owned_by")
            candidate = {"upstream_model_id": name, "owned_by": None}
            if isinstance(owner, str) and 0 < len(owner.strip()) <= 255 and key not in owner:
                candidate["owned_by"] = owner.strip()
            label = item.get("name") or item.get("display_name")
            if isinstance(label, str) and 0 < len(label.strip()) <= 255 and key not in label:
                candidate["upstream_name"] = label.strip()
            models.setdefault(name.lower(), candidate)
        if page.get("has_more") is not True:
            return {"models": list(models.values()), "reason": None if models else "empty"}
        cursor = page.get("last_id")
        if not isinstance(cursor, str) or not cursor or len(cursor) > 255 or key in cursor:
            raise ValueError("Missing cursor")
        params = {"after": cursor}
    return {"models": [], "reason": "page_limit"}
