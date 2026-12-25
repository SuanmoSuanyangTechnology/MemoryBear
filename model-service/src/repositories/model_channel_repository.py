"""model_channels 渠道登记表数据访问。

幂等合并键 (provider, tenant_id, api_base, credential_sha256) 由 DB 唯一约束兜底；
写原语均为单语句原子操作（union/unbind/delete_if_empty），避免 read-modify-write 竞态。
事务边界在调用方（服务层/迁移脚本），本仓库只 flush。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from redbear_model import ChannelSource
from sqlalchemy import ColumnElement, case, delete, func, literal, or_, select, text, update
from sqlalchemy.orm import Session

from ..models.models_model import ModelChannel, ModelConfig
from ..utils.datetime_utils import utcnow_naive

# update_attributes 中 api_base 的哨兵：显式传 None 表示"改为 NULL"，传 _UNSET 表示"不改"
_UNSET = object()


def channel_updated_at() -> ColumnElement[datetime]:
    """仅平台行的版本需要严格推进，防止同微秒写入或时钟回拨。"""
    now = utcnow_naive()
    return case(
        (ModelChannel.source == ChannelSource.PLATFORM,
         func.greatest(now, ModelChannel.updated_at + timedelta(microseconds=1))),
        else_=now,
    )


class ModelChannelRepository:
    def __init__(self, db: Session):
        self.db = db

    # ---- 读 ----
    def get(self, channel_id: uuid.UUID) -> ModelChannel | None:
        return self.db.execute(
            select(ModelChannel).where(ModelChannel.id == channel_id)
        ).scalars().first()

    def has_legacy_owner(self, channel_id: uuid.UUID, name: str | None = None) -> bool:
        """先锁住待删除渠道，防止回填配置的唯一凭据被删除或解绑。"""
        self.db.execute(select(ModelChannel.id).where(ModelChannel.id == channel_id).with_for_update())
        stmt = select(ModelConfig.id).where(
            ModelConfig.custom_channel_id == channel_id,
            ModelConfig.is_legacy_channel.is_(True),
            ModelConfig.custom_removed_at.is_(None),
        )
        if name is not None:
            stmt = stmt.where(ModelConfig.name == name)
        return self.db.scalar(stmt.order_by(ModelConfig.id).limit(1).with_for_update()) is not None

    def get_by_credential(
        self,
        *,
        provider: str,
        tenant_id: uuid.UUID,
        api_base: str | None,
        credential_sha256: str,
    ) -> ModelChannel | None:
        stmt = select(ModelChannel).where(
            ModelChannel.provider == provider,
            ModelChannel.tenant_id == tenant_id,
            ModelChannel.credential_sha256 == credential_sha256,
        )
        if api_base is None:
            stmt = stmt.where(ModelChannel.api_base.is_(None))
        else:
            stmt = stmt.where(ModelChannel.api_base == api_base)
        return self.db.execute(stmt).scalars().first()

    def list_tenant(
        self,
        *,
        tenant_id: uuid.UUID,
        provider: str | None = None,
        is_active: bool | None = None,
        source: str | None = None,
        model_name: str | None = None,
    ) -> list[ModelChannel]:
        stmt = select(ModelChannel).where(ModelChannel.tenant_id == tenant_id)
        if provider is not None:
            stmt = stmt.where(ModelChannel.provider == provider)
        if is_active is not None:
            stmt = stmt.where(ModelChannel.is_active.is_(is_active))
        if source is not None:
            stmt = stmt.where(ModelChannel.source == source)
        rows = list(self.db.execute(stmt).scalars().all())
        if model_name is None:
            return rows
        # 自定义渠道清单为空时不匹配模型。
        return [
            ch for ch in rows if model_name in ch.model_names
            or (ch.source != ChannelSource.CUSTOM and not ch.model_names)
        ]

    def exists_covering(
        self,
        *,
        tenant_id: uuid.UUID,
        provider: str,
        model_name: str | None = None,
        source: str | None = None,
    ) -> bool:
        """是否存在覆盖目标（模型或 provider 级）的渠道，**不按 is_active 过滤**。

        启用前置检查用：区分"有渠道但全部停用"与"从未登记渠道"。
        """
        conditions = [
            ModelChannel.tenant_id == tenant_id,
            ModelChannel.provider == provider,
        ]
        if source is not None:
            conditions.append(ModelChannel.source == source)
        else:
            conditions.append(ModelChannel.source != ChannelSource.CUSTOM)
        if model_name is not None:
            conditions.append(
                or_(
                    (ModelChannel.source != ChannelSource.CUSTOM)
                    & (ModelChannel.model_names == text("'[]'::jsonb")),
                    ModelChannel.model_names.has_key(model_name),
                )
            )
        stmt = select(ModelChannel.id).where(*conditions).limit(1)
        return self.db.execute(stmt).first() is not None

    # ---- 写 ----
    def create(
        self,
        *,
        tenant_id: uuid.UUID,
        provider: str,
        model_names: list[str],
        api_base: str | None,
        credential_encrypted: str,
        credential_sha256: str,
        credential_masked: str,
        source: str = "manual",
        remark: str | None = None,
        created_by: uuid.UUID | None = None,
        priority: int = 0,
        extra: dict | None = None,
    ) -> ModelChannel:
        row = ModelChannel(
            tenant_id=tenant_id,
            provider=provider,
            model_names=list(model_names),
            api_base=api_base,
            credential_encrypted=credential_encrypted,
            credential_sha256=credential_sha256,
            credential_masked=credential_masked,
            priority=priority,
            source=source,
            extra=extra or {},
            remark=remark,
            created_by=created_by,
        )
        self.db.add(row)
        self.db.flush()
        return row

    def union_model_name(self, channel_id: uuid.UUID, model_name: str) -> bool:
        """点名渠道并集 ∪ {model_name}：jsonb ? 标量成员判断做守卫，无重复并入。"""
        result = self.db.execute(
            update(ModelChannel)
            .where(
                ModelChannel.id == channel_id,
                ~ModelChannel.model_names.has_key(model_name),
            )
            .values(
                model_names=ModelChannel.model_names.concat(
                    func.jsonb_build_array(model_name)
                ),
                updated_at=utcnow_naive(),
            )
        )
        return result.rowcount > 0

    def promote_to_provider_level(self, channel_id: uuid.UUID) -> bool:
        """点名渠道 → provider 级：model_names 置空（单语句整体替换，无读改写）。

        '[]' 守卫：已是 provider 级的行 no-op（防并发/重复升级）。
        """
        result = self.db.execute(
            update(ModelChannel)
            .where(
                ModelChannel.id == channel_id,
                ModelChannel.model_names != text("'[]'::jsonb"),
            )
            .values(model_names=[], updated_at=utcnow_naive())
        )
        return result.rowcount > 0

    def unbind_model_name(self, channel_id: uuid.UUID, model_name: str) -> bool:
        """移除点名渠道中的模型名（单语句重建去元素，无读改写）。

        jsonb ? 成员存在守卫保证：名字不在覆盖集时是 no-op，不会整列重写。
        """
        result = self.db.execute(
            text(
                """
                UPDATE model_channels
                SET model_names = COALESCE(
                        (SELECT jsonb_agg(elem)
                           FROM jsonb_array_elements_text(model_channels.model_names) AS e(elem)
                          WHERE elem <> :model_name),
                        '[]'::jsonb),
                    updated_at = :ts
                WHERE id = :channel_id
                  AND model_names ? :model_name
                """
            ),
            {"model_name": model_name, "ts": utcnow_naive(), "channel_id": channel_id},
        )
        if result.rowcount > 0:
            # text SQL 绕过 ORM 不同步 identity map，需过期已加载实例防 stale 读
            self.db.expire_all()
        return result.rowcount > 0

    def delete_if_empty(self, channel_id: uuid.UUID) -> bool:
        """点名渠道清空后删行；'[]' 守卫防并发并集（并集先提交则本语句 no-op）。"""
        result = self.db.execute(
            delete(ModelChannel).where(
                ModelChannel.id == channel_id,
                ModelChannel.model_names == text("'[]'::jsonb"),
            )
        )
        return result.rowcount > 0

    def delete(self, channel_id: uuid.UUID) -> None:
        row = self.db.get(ModelChannel, channel_id)
        if row is not None:
            self.db.delete(row)

    def delete_tenant_channels(self, tenant_id: uuid.UUID) -> int:
        """批量删除租户渠道并返回行数。"""
        result = self.db.execute(
            delete(ModelChannel).where(ModelChannel.tenant_id == tenant_id)
        )
        return result.rowcount

    def update_attributes(
        self,
        channel_id: uuid.UUID,
        *,
        priority: int | None = _UNSET,
        remark: str | None = _UNSET,
        api_base: str | None = _UNSET,   # _UNSET=不改；None=清空为 NULL；str=更新端点
        is_active: bool | None = _UNSET,
        extra: dict | None = _UNSET,     # _UNSET=不改；dict=整体替换（企业语义元数据）
    ) -> ModelChannel:
        values: dict = {}
        if priority is not _UNSET:
            values["priority"] = priority
        if remark is not _UNSET:
            values["remark"] = remark
        if api_base is not _UNSET:
            values["api_base"] = api_base
        if is_active is not _UNSET:
            values["is_active"] = is_active
        if extra is not _UNSET:
            # 旧账修补只能补缺失字段，保留并发提交的撤销标记及凭据来源。
            patch = {
                k: v for k, v in (extra or {}).items() if k not in ("revoked", "local_credential")
            }
            merged = literal(patch, type_=ModelChannel.extra.type).op("||")(ModelChannel.extra)
            values["extra"] = case(
                (ModelChannel.source == ChannelSource.PLATFORM, merged),
                else_=literal(extra or {}, type_=ModelChannel.extra.type),
            )
        if values:
            values["updated_at"] = channel_updated_at()
            self.db.execute(
                update(ModelChannel).where(ModelChannel.id == channel_id).values(**values)
            )
        row = self.get(channel_id)
        if row is None:
            raise LookupError(f"model channel {channel_id} not found")
        return row

    def update_credential(
        self,
        channel_id: uuid.UUID,
        *,
        credential_encrypted: str,
        credential_sha256: str,
        credential_masked: str,
    ) -> ModelChannel:
        self.db.execute(
            update(ModelChannel)
            .where(ModelChannel.id == channel_id)
            .values(
                credential_encrypted=credential_encrypted,
                credential_sha256=credential_sha256,
                credential_masked=credential_masked,
                updated_at=utcnow_naive(),
            )
        )
        row = self.get(channel_id)
        if row is None:
            raise LookupError(f"model channel {channel_id} not found")
        return row


__all__ = ["ModelChannelRepository"]
