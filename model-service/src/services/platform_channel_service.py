"""按租户开通 SpeedBear 平台渠道。重复开通只回读，清理只用于物理删除租户。"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

from redbear_model import ChannelSource
from redis.exceptions import RedisError
from sqlalchemy import delete, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ..errors import BizCode, BusinessException
from ..models.base import utcnow_naive
from ..models.models_model import ModelBase, ModelChannel, ModelConfig, ModelProvider
from ..infrastructure.redis_cache import invalidate_workspace_model_options
from .channel_service import ChannelService, describe_channel
from .enterprise_loader import get_platform_semantics

logger = logging.getLogger(__name__)
PROVIDER = ModelProvider.SPEEDBEAR.value


def _invalidate(db: Session, tenant_id: uuid.UUID) -> None:
    # 事务已提交，不能把缓存故障报成开通失败而触发官网或 SSO 清理。
    try:
        ChannelService(db).invalidate_runtime(
            tenant_id=tenant_id, provider=PROVIDER, model_names=None
        )
    except (RedisError, SQLAlchemyError):
        logger.warning("平台渠道已变更，缓存失效失败 tenant_id=%s", tenant_id)


def _locked_channel(db: Session, tenant_id: uuid.UUID) -> ModelChannel | None:
    rows = db.scalars(
        select(ModelChannel)
        .filter_by(tenant_id=tenant_id, provider=PROVIDER, source=ChannelSource.PLATFORM)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    if len(rows) > 1:
        raise BusinessException("租户存在多条平台渠道，请先核对历史关联", BizCode.STATE_CONFLICT)
    if not rows:
        return None
    extra = rows[0].extra
    if not isinstance(extra, dict) or ("revoked" in extra and extra["revoked"] is not True):
        raise BusinessException("平台渠道授权状态异常", BizCode.STATE_CONFLICT)
    return rows[0]


def _view(channel: ModelChannel) -> dict[str, Any]:
    return {
        **describe_channel(channel),
        "revoked": "revoked" in channel.extra,
        "updated_at": channel.updated_at.isoformat() if channel.updated_at is not None else None,
    }


def _new_channel(db: Session, tenant_id: uuid.UUID, history_id: str | None) -> dict[str, Any]:
    credential = get_platform_semantics().issue_local_channel()
    encrypted, fingerprint, masked = ChannelService(db).protect(
        PROVIDER, tenant_id, credential.credential
    )
    extra = dict(credential.channel_extra)
    if history_id is not None:
        extra["gateway_api_key_id"] = history_id
    return dict(
        tenant_id=tenant_id,
        provider=PROVIDER,
        source=ChannelSource.PLATFORM,
        credential_encrypted=encrypted,
        credential_sha256=fingerprint,
        credential_masked=masked,
        extra=extra,
    )


def _insert_channels() -> Any:
    return insert(ModelChannel).on_conflict_do_nothing(
        index_elements=[ModelChannel.tenant_id],
        index_where=text("provider = 'speedbear' AND source = 'platform'"),
    )


class PlatformChannelService:
    """平台渠道的唯一授权写入口。"""

    @staticmethod
    def provision(
        db: Session, *, tenant_id: uuid.UUID, opening_id: uuid.UUID | None = None
    ) -> dict[str, Any]:
        """仅按可信租户签发本地凭据，并发首开由唯一索引裁决。"""
        with db.begin():
            channel = _locked_channel(db, tenant_id)
            if channel is not None:
                return {"channel": _view(channel), "metadata": {}}

            values = _new_channel(db, tenant_id, None)
            if opening_id is not None:
                values["extra"]["opening_id"] = str(opening_id)
            channel = db.scalar(_insert_channels().values(**values).returning(ModelChannel))
            if channel is None:
                channel = _locked_channel(db, tenant_id)
                if channel is None:
                    raise BusinessException("平台渠道已变更", BizCode.STATE_CONFLICT)
                return {"channel": _view(channel), "metadata": {}}
            result = {"channel": _view(channel), "metadata": {}}
        _invalidate(db, tenant_id)
        return result

    @staticmethod
    def reconcile(db: Session, tenants: dict[uuid.UUID, str | None]) -> dict[str, str]:
        """存量授权只补缺。旧上游编号仅用于核对，不读取旧凭据或触发派额。"""
        from collections import Counter
        from .model_plaza_service import ModelPlazaService
        from .channel_registry import notify_channel_change

        ids = sorted(tenants)
        history = Counter(value for value in tenants.values() if value is not None)
        query = select(ModelChannel.id, ModelChannel.tenant_id, ModelChannel.is_active, ModelChannel.extra,
                       ModelChannel.api_base).where(
            ModelChannel.provider == PROVIDER, ModelChannel.source == ChannelSource.PLATFORM
        )
        statuses: dict[uuid.UUID, str] = {}
        with db.begin():
            rows = db.execute(query.where(or_(
                ModelChannel.tenant_id.in_(ids),
                ModelChannel.extra["gateway_api_key_id"].astext.in_(list(history)),
            )).order_by(ModelChannel.tenant_id, ModelChannel.id).with_for_update()).all()
            claimed = set()
            for row in rows:
                tid = row.tenant_id
                extra = row.extra
                if not isinstance(extra, dict):
                    if tid in tenants:
                        statuses[tid] = "conflict"
                    continue
                key = extra.get("gateway_api_key_id")
                if key is not None:
                    key = str(key)
                    if key in history and tenants.get(tid) != key:
                        claimed.add(key)
                if tid not in tenants:
                    continue
                if (tid in statuses or row.api_base is not None
                        or (key is not None and tenants[tid] not in (None, key))
                        or ("revoked" in extra and extra["revoked"] is not True)):
                    statuses[tid] = "conflict"
                elif "revoked" in extra:
                    statuses[tid] = "revoked"
                else:
                    statuses[tid] = "existing" if row.is_active else "disabled"
            for tid, key in tenants.items():
                if key is not None and (key in claimed or history[key] > 1):
                    statuses[tid] = "conflict"

            # 登录可能早于存量任务创建本地渠道，只补经双方核对过的历史编号。
            links = []
            for row in rows:
                tid = row.tenant_id
                if (statuses.get(tid) == "existing" and tenants[tid] is not None
                        and row.extra.get("local_credential") is True
                        and row.extra.get("gateway_api_key_id") is None):
                    links.append({"id": row.id, "extra": {**row.extra, "gateway_api_key_id": tenants[tid]}})
            if links:
                db.execute(update(ModelChannel), links)

            missing = [tid for tid in ids if tid not in statuses]
            if missing:
                inserted = set(db.scalars(
                    _insert_channels().values([_new_channel(db, tid, tenants[tid]) for tid in missing])
                    .returning(ModelChannel.tenant_id)
                ))
                if len(inserted) != len(missing):
                    # 并发首开已有赢家。本批回滚，下一轮基于最新授权重新分类。
                    raise BusinessException("渠道已变化，请重试", BizCode.STATE_CONFLICT)
                statuses.update(dict.fromkeys(missing, "created"))
            active = [tid for tid in ids if statuses[tid] in ("created", "existing")]
            created = ModelPlazaService.add_missing_official_models(db, active)
        if missing or links:
            notify_channel_change(None, PROVIDER)
        if created:
            invalidate_workspace_model_options((), public_catalog_changed=True)
        elif missing:
            invalidate_workspace_model_options(active)
        return {str(tid): statuses[tid] for tid in ids}

    @staticmethod
    def abort_opening(db: Session, tenant_id: uuid.UUID, opening_id: uuid.UUID) -> int:
        """新租户开户失败时仅回收平台配置和渠道，保留自备配置与其他来源的渠道。"""
        with db.begin():
            channel = _locked_channel(db, tenant_id)
            if channel is None:
                return 0
            if channel.extra.get("opening_id") != str(opening_id):
                raise BusinessException("渠道不属于本次开通", BizCode.STATE_CONFLICT)
            db.execute(delete(ModelConfig).where(
                ModelConfig.tenant_id == tenant_id,
                ModelConfig.created_at >= channel.created_at,
                ModelConfig.provider == PROVIDER,
                ModelConfig.channel_id.is_(None),
                ModelConfig.model_id.in_(select(ModelBase.id).where(ModelBase.is_official.is_(True))),
                ModelConfig.is_public.is_(False),
            ).execution_options(synchronize_session=False))
            db.delete(channel)
        _invalidate(db, tenant_id)
        invalidate_workspace_model_options([tenant_id])
        return 1

    @staticmethod
    def change(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        channel_id: uuid.UUID,
        action: str,
        expected_updated_at: datetime | None,
    ) -> dict[str, Any]:
        with db.begin():
            channel = _locked_channel(db, tenant_id)
            if channel is None or channel.id != channel_id:
                raise BusinessException("租户平台渠道不存在", BizCode.NOT_FOUND)
            if channel.updated_at != expected_updated_at:
                raise BusinessException("平台渠道已变更，请刷新", BizCode.STATE_CONFLICT)
            revoked = "revoked" in channel.extra
            if revoked != (action == "reissue"):
                raise BusinessException(
                    "仅已撤销渠道允许重签，撤销后须先重签", BizCode.STATE_CONFLICT
                )
            if action in ("enable", "disable"):
                enabled = action == "enable"
                if channel.is_active == enabled:
                    return {"channel": _view(channel)}
                channel.is_active = enabled
            elif action == "revoke":
                channel.is_active = False
                channel.extra = {**channel.extra, "revoked": True}
            elif action in ("rotate", "reissue"):
                credential = get_platform_semantics().issue_local_channel()
                (
                    channel.credential_encrypted,
                    channel.credential_sha256,
                    channel.credential_masked,
                ) = ChannelService(db).protect(PROVIDER, tenant_id, credential.credential)
                extra = {**channel.extra, **credential.channel_extra}
                if action == "reissue":
                    extra.pop("revoked")
                    channel.is_active = True
                channel.extra = extra
            else:
                raise BusinessException("未知平台渠道操作", BizCode.INVALID_PARAMETER)
            now = utcnow_naive()
            if expected_updated_at is not None:
                now = max(now, expected_updated_at + timedelta(microseconds=1))
            channel.updated_at = now
            result = {"channel": _view(channel)}
        _invalidate(db, tenant_id)
        return result

    @staticmethod
    def delete_tenant_channels(db: Session, *, tenant_id: uuid.UUID) -> int:
        """删该租户全部渠道（租户物理删除前置），返回删除行数。"""
        with db.begin():
            return ChannelService(db).delete_tenant_channels(tenant_id)


__all__ = ["PlatformChannelService"]
