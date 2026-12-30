"""分组候选、回显和保存共用成员身份与渠道校验，不把展示字段写入声明。"""

from collections.abc import Sequence
from uuid import UUID

from redbear_model import ChannelSnapshot
from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from ..errors import BizCode, BusinessException
from ..infrastructure.model_provider_config import validate_provider_supports_model_type
from ..models.models_model import ModelChannel, ModelConfig, ModelProvider
from ..schemas.model_schema import CompositeMemberSpec
from .channel_registry import (
    MemberKey,
    candidate_channels_batch_sync,
    custom_callable,
    management_members,
    platform_model_id,
)
from .model_profile_view import normalize_type, wire_model_config


def _reason(row: ModelConfig, has_channel: bool, *, member: bool = True) -> str | None:
    if row.model_base and row.model_base.is_deprecated:
        return "deprecated"
    if not row.is_active:
        return "disabled"
    if row.custom_channel_id is not None:
        if not custom_callable(row):
            return "unsupported"
    elif member and row.provider != ModelProvider.COMPOSITE:
        if validate_provider_supports_model_type(row.provider, row.type):
            return "unsupported"
        if row.provider == ModelProvider.SPEEDBEAR:
            upstream = platform_model_id(row)
            if type(upstream) not in (str, int) or not str(upstream).strip():
                return "unconfigured"
    return None if has_channel else "no_channel"


def _matches(row: ModelConfig, spec: CompositeMemberSpec, family: str) -> bool:
    return (row.provider, row.name) == (spec.provider, spec.model_name) and normalize_type(
        row.type
    ) == normalize_type(family)


def resolve_new_members(
    db: Session,
    tenant_id: UUID,
    family: str,
    members: list[CompositeMemberSpec] | None,
    *,
    is_public: bool,
    previous: Sequence[CompositeMemberSpec] = (),
) -> list[CompositeMemberSpec]:
    """普通名称声明仅核对已有配置的类型，自备 ID 和受管平台成员须确认来源。"""
    if not members:
        return []
    prior = {m.key: m for m in previous}
    unique: dict[MemberKey, CompositeMemberSpec] = {}
    for spec in members:
        if spec.provider == ModelProvider.COMPOSITE:
            raise BusinessException("不允许嵌套组合模型", BizCode.INVALID_PARAMETER)
        if is_public and spec.model_config_id is not None:
            raise BusinessException("自定义模型仅限本租户使用", BizCode.INVALID_PARAMETER)
        if unique.setdefault(spec.key, spec) != spec or prior.get(spec.key, spec) != spec:
            raise BusinessException("同一成员声明不一致", BizCode.INVALID_PARAMETER)

    added = unique.keys() - prior.keys()
    if added:
        custom_ids = [key for key in added if isinstance(key, UUID)]
        if custom_ids:
            # 与连接切换供应商互斥。按相同顺序锁定新增绑定，再校验声明。
            db.execute(
                select(ModelConfig.id)
                .where(
                    ModelConfig.tenant_id == tenant_id,
                    ModelConfig.id.in_(custom_ids),
                    ModelConfig.custom_channel_id.is_not(None),
                )
                .order_by(ModelConfig.id)
                .with_for_update(read=True)
            ).all()
        rows = management_members(db, tenant_id, added)
        bound = {
            key for key in added if isinstance(key, UUID) or key[0] == ModelProvider.SPEEDBEAR
        }
        channels = {}
        if bound:
            channels = candidate_channels_batch_sync(
                db, [row for key, row in rows.items() if key in bound and row is not None],
                tenant_id, for_members=True,
            )
        for key in added:
            row = rows.get(key)
            if row is None and key not in bound:
                continue
            if (
                row is None
                or not _matches(row, unique[key], family)
                or (key in bound and _reason(row, bool(channels[row.id])))
            ):
                raise BusinessException(
                    "成员不存在、类型不符或当前不可用", BizCode.INVALID_PARAMETER
                )
    return list(unique.values())


def _source(
    row: ModelConfig,
    names: dict[UUID, str],
    channels: list[ChannelSnapshot],
) -> dict:
    if row.custom_channel_id is not None:
        name = names.get(row.custom_channel_id)
        return {"source": "custom" if name else None, "connection_name": name}
    if row.provider == ModelProvider.SPEEDBEAR and row.is_public:
        source = "official"
    elif channels:
        source = "official" if channels[0].source == "platform" else "custom"
    else:
        source = None
    return {"source": source, "connection_name": None}


def management_views(
    db: Session,
    tenant_id: UUID,
    rows: Sequence[ModelConfig],
    *,
    candidates: bool = False,
) -> dict[UUID, dict]:
    """整页批量读取，保留已停用连接的名称。配置原文和有序成员摘要分别序列化。"""
    items = {row.id: wire_model_config(row) for row in rows}
    keys = {spec.key for item in items.values() for spec in item.members}
    if candidates:
        keys.update((r.provider, r.name) for r in rows if r.custom_channel_id is None)
    members = management_members(db, tenant_id, keys)
    configs = {row.id: row for row in members.values() if row is not None}
    member_ids = set(configs)
    configs.update({row.id: row for row in rows})
    chains = candidate_channels_batch_sync(
        db, list(configs.values()), tenant_id, for_members=candidates or bool(keys)
    )
    ids = {r.custom_channel_id for r in configs.values() if r.custom_channel_id is not None}
    names = {}
    if ids:
        channels = db.scalars(
            select(ModelChannel)
            .options(load_only(ModelChannel.id, ModelChannel.provider, ModelChannel.extra))
            .where(
                ModelChannel.id.in_(ids),
                ModelChannel.tenant_id == tenant_id,
                ModelChannel.source.in_(("manual", "custom")),
            )
        )
        names = {channel.id: channel.connection_name for channel in channels}
    reasons = {
        key: _reason(row, bool(chains[key]), member=candidates or key in member_ids)
        for key, row in configs.items()
    }
    result = {}
    for row in rows:
        item = items[row.id]
        view = item.model_dump(mode="json")
        result[row.id] = view
        view["is_available"] = reasons[row.id] is None
        if row.provider != ModelProvider.COMPOSITE:
            view.update(_source(row, names, chains[row.id]))
            if candidates:
                view["display_name"] = row.display_name or row.name
            if candidates and row.custom_channel_id is None:
                # 名称声明必须能在保存时唯一命中此配置，不能直接添加公开别名。
                target = members.get((row.provider, row.name))
                if target is None or target.id != row.id:
                    view["is_available"] = False
            continue

        for spec, summary in zip(item.members, view["members"], strict=True):
            model = members.get(spec.key)
            summary.update(
                display_name=spec.model_name,
                logo=None,
                source=None,
                connection_name=None,
                is_available=False,
                unavailable_reason="ambiguous"
                if spec.key in members and model is None
                else "missing",
            )
            if model is None or (
                spec.model_config_id is not None and (row.is_public or row.tenant_id != tenant_id)
            ):
                continue
            if not _matches(model, spec, row.type):
                summary["unavailable_reason"] = "mismatch"
                continue
            reason = reasons[model.id]
            summary.update(
                display_name=model.display_name or spec.model_name,
                logo=model.logo,
                is_available=reason is None,
                unavailable_reason=reason,
                **_source(model, names, chains[model.id]),
            )
        view["is_available"] = view["is_available"] and any(
            m["is_available"] for m in view["members"]
        )
    return result
