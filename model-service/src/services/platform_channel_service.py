"""按租户开通 SpeedBear 平台渠道。重复开通只回读，清理只用于物理删除租户。"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

from redbear_model import ChannelSource
from redis.exceptions import RedisError
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ..errors import BizCode, BusinessException
from ..models.base import utcnow_naive
from ..models.models_model import ModelChannel, ModelProvider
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


class PlatformChannelService:
    """平台渠道的唯一授权写入口。"""

    @staticmethod
    def provision(db: Session, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        """仅按可信租户签发本地凭据，并发首开由唯一索引裁决。"""
        with db.begin():
            channel = _locked_channel(db, tenant_id)
            if channel is not None:
                return {"channel": _view(channel), "metadata": {}}

            credential = get_platform_semantics().issue_local_channel()
            encrypted, fingerprint, masked = ChannelService(db).protect(
                PROVIDER, tenant_id, credential.credential
            )
            channel = db.scalar(
                insert(ModelChannel)
                .values(
                    tenant_id=tenant_id,
                    provider=PROVIDER,
                    source=ChannelSource.PLATFORM,
                    credential_encrypted=encrypted,
                    credential_sha256=fingerprint,
                    credential_masked=masked,
                    extra=credential.channel_extra,
                )
                .on_conflict_do_nothing(
                    index_elements=[ModelChannel.tenant_id],
                    index_where=text("provider = 'speedbear' AND source = 'platform'"),
                )
                .returning(ModelChannel)
            )
            if channel is None:
                channel = _locked_channel(db, tenant_id)
                if channel is None:
                    raise BusinessException("平台渠道已变更", BizCode.STATE_CONFLICT)
                return {"channel": _view(channel), "metadata": {}}
            result = {"channel": _view(channel), "metadata": {}}
        _invalidate(db, tenant_id)
        return result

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
