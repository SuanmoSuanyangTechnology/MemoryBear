"""Tenant model plaza, add, cancel and default-resolution projections."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Text, cast, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from ..errors import BizCode, BusinessException
from ..infrastructure.redis_cache import invalidate_workspace_model_options
from ..models.models_model import (
    LLM_FAMILY_TYPES,
    ModelBase,
    ModelChannel,
    ModelConfig,
    ModelProvider,
)
from ..utils.datetime_utils import to_timestamp_ms
from .model_catalog_service import _display_name, _listing_status, _metadata
from .model_impact_service import collect_model_impact
from .model_pricing_service import ModelPricingService
from .model_profile_view import normalize_type

_PLAZA_TYPE_KEYS = ("llm", "omni", "image", "video", "asr", "embedding", "rerank")
_PLAZA_TYPE_ALIASES = {
    "vision": "image",
    "audio": "asr",
    "multimodal": "omni",
    "text": "llm",
    "code": "llm",
}


def _normalize_plaza_type(value: str | None) -> str | None:
    if value is None:
        return None
    key = normalize_type(value)
    if not key or key == "all":
        return None
    return _PLAZA_TYPE_ALIASES.get(key, key)


def _plaza_type_key(model_type: Any, is_omni: Any) -> str:
    if bool(is_omni):
        return "omni"
    key = normalize_type(model_type)
    if key in _PLAZA_TYPE_KEYS:
        return key
    return key or "other"


def _apply_plaza_type_filter(query: Any, model_type: str | None) -> Any:
    key = _normalize_plaza_type(model_type)
    if key is None:
        return query
    if key == "omni":
        return query.filter(ModelBase.is_omni.is_(True))
    if key == "llm":
        return query.filter(
            ModelBase.type.in_(LLM_FAMILY_TYPES), ModelBase.is_omni.is_(False)
        )
    return query.filter(ModelBase.type == key)


def _build_type_counts(rows: list[Any]) -> tuple[dict[str, int], int]:
    counts = {key: 0 for key in _PLAZA_TYPE_KEYS}
    total = 0
    for model_type, is_omni, count in rows:
        value = int(count or 0)
        total += value
        key = _plaza_type_key(model_type, is_omni)
        counts[key] = counts.get(key, 0) + value
    return {"all": total, **counts}, total


def _public_model_payload(
    model: ModelBase,
    *,
    price_version: Any | None,
    config: ModelConfig | None,
) -> dict[str, Any]:
    metadata = _metadata(model)
    return {
        "model_base_id": str(model.id),
        "name": model.name,
        "display_name": _display_name(model),
        "description": getattr(model, "description", None),
        "logo": getattr(model, "logo", None),
        "tags": list(getattr(model, "tags", None) or []),
        "type": model.type,
        "is_official": bool(getattr(model, "is_official", False)),
        "listing_status": _listing_status(model),
        "context_length": getattr(model, "context_length", None),
        "max_input_tokens": None,
        "max_output_tokens": getattr(model, "max_output_tokens", None),
        "billing_type": getattr(model, "billing_type", None),
        "capability": list(getattr(model, "capability", None) or []),
        "capability_tags": list(metadata.get("capability_tags") or []),
        "input_modalities": list(getattr(model, "input_modalities", None) or []),
        "output_modalities": list(getattr(model, "output_modalities", None) or []),
        "features": list(getattr(model, "features", None) or []),
        "is_omni": bool(getattr(model, "is_omni", False)),
        "sale_prices": price_version.sale_prices if price_version else None,
        "unit_bases": price_version.unit_bases if price_version else None,
        "is_added": config is not None,
        "model_config_id": str(config.id) if config else None,
        "published_at": to_timestamp_ms(getattr(model, "published_at", None)),
        "created_at": to_timestamp_ms(getattr(model, "created_at", None)),
        "updated_at": to_timestamp_ms(
            getattr(model, "updated_at", None) or getattr(model, "created_at", None)
        ),
        "lifecycle": metadata.get("lifecycle"),
    }


def _build_tenant_platform_config(model: ModelBase, *, tenant_id: uuid.UUID) -> ModelConfig:
    return ModelConfig(
        model_id=model.id,
        channel_id=None,
        tenant_id=tenant_id,
        name=model.name,
        display_name=_display_name(model),
        provider=ModelProvider.SPEEDBEAR.value,
        type=normalize_type(model.type),
        logo=getattr(model, "logo", None),
        description=getattr(model, "description", None),
        is_active=True,
        is_public=False,
        is_composite=False,
        capability=list(getattr(model, "capability", None) or []),
        is_omni=bool(getattr(model, "is_omni", False)),
        input_modalities=list(getattr(model, "input_modalities", None) or []),
        output_modalities=list(getattr(model, "output_modalities", None) or []),
        features=list(getattr(model, "features", None) or []),
        config={},
        load_balance_strategy="none",
    )


def _official_model_available(model: ModelBase | None) -> bool:
    if model is None:
        return False
    lifecycle = _metadata(model).get("lifecycle")
    lifecycle_unavailable = isinstance(lifecycle, dict) and (
        lifecycle.get("phase") == "retired" or lifecycle.get("is_callable") is False
    )
    return (
        bool(getattr(model, "is_official", False))
        and _listing_status(model) == "listed"
        and not bool(getattr(model, "is_deprecated", False))
        and getattr(model, "upstream_missing_at", None) is None
        and not lifecycle_unavailable
    )


class ModelPlazaService:
    @staticmethod
    def list_plaza(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        page: int,
        pagesize: int,
        keyword: str | None = None,
        only_added: bool = False,
        model_type: str | None = None,
        is_official: bool | None = None,
    ) -> dict[str, Any]:
        added_exists = (
            db.query(ModelConfig.id)
            .filter(
                ModelConfig.tenant_id == tenant_id,
                ModelConfig.model_id == ModelBase.id,
                ModelConfig.provider == ModelProvider.SPEEDBEAR.value,
                ModelConfig.channel_id.is_(None),
            )
            .exists()
        )
        base_filters = [ModelBase.provider == ModelProvider.SPEEDBEAR.value]
        if only_added:
            base_filters.append(added_exists)
        else:
            base_filters.append(ModelBase.listing_status == "listed")
        if keyword and keyword.strip():
            pattern = f"%{keyword.strip()}%"
            base_filters.append(
                or_(
                    ModelBase.name.ilike(pattern),
                    ModelBase.description.ilike(pattern),
                    cast(ModelBase.tags, Text).ilike(pattern),
                    cast(ModelBase.upstream_metadata, Text).ilike(pattern),
                )
            )
        if is_official is not None:
            base_filters.append(ModelBase.is_official.is_(is_official))

        query = _apply_plaza_type_filter(db.query(ModelBase).filter(*base_filters), model_type)
        total = query.count()
        rows = (
            query.order_by(
                ModelBase.is_official.desc(),
                ModelBase.name.asc(),
                ModelBase.id.asc(),
            )
            .offset((page - 1) * pagesize)
            .limit(pagesize)
            .all()
        )

        type_rows = (
            db.query(ModelBase.type, ModelBase.is_omni, func.count(ModelBase.id))
            .filter(*base_filters)
            .group_by(ModelBase.type, ModelBase.is_omni)
            .all()
        )
        type_counts, total_count = _build_type_counts(type_rows)
        added_rows = (
            db.query(func.count(func.distinct(ModelConfig.model_id)))
            .join(ModelBase, ModelConfig.model_id == ModelBase.id)
            .filter(
                ModelConfig.tenant_id == tenant_id,
                ModelConfig.provider == ModelProvider.SPEEDBEAR.value,
                ModelConfig.channel_id.is_(None),
                ModelBase.provider == ModelProvider.SPEEDBEAR.value,
            )
            .all()
        )
        added_count = int(added_rows[0][0] or 0) if added_rows else 0

        page_meta = {
            "page": page,
            "pagesize": pagesize,
            "total": total,
            "hasnext": page * pagesize < total,
        }
        if not rows:
            return {
                "items": [],
                "page": page_meta,
                "type_counts": type_counts,
                "total_count": total_count,
                "added_count": added_count,
            }

        model_ids = [row.id for row in rows]
        versions = ModelPricingService.current_versions_for_models(db, rows)
        config_rows = (
            db.query(ModelConfig)
            .filter(
                ModelConfig.tenant_id == tenant_id,
                ModelConfig.model_id.in_(model_ids),
                ModelConfig.provider == ModelProvider.SPEEDBEAR.value,
                ModelConfig.channel_id.is_(None),
            )
            .order_by(
                ModelConfig.is_active.desc(), ModelConfig.created_at.asc(), ModelConfig.id.asc()
            )
            .all()
        )
        config_by_model: dict[uuid.UUID, ModelConfig] = {}
        for config in config_rows:
            if config.model_id is not None:
                config_by_model.setdefault(config.model_id, config)
        items = [
            _public_model_payload(
                row,
                price_version=versions.get(row.id),
                config=config_by_model.get(row.id),
            )
            for row in rows
        ]
        return {
            "items": items,
            "page": page_meta,
            "type_counts": type_counts,
            "total_count": total_count,
            "added_count": added_count,
        }

    @staticmethod
    def add_from_plaza(
        db: Session, *, tenant_id: uuid.UUID, model_base_id: uuid.UUID
    ) -> dict[str, Any]:
        model = db.query(ModelBase).filter(ModelBase.id == model_base_id).with_for_update().first()
        if not model:
            raise BusinessException("模型目录不存在", BizCode.MODEL_NOT_FOUND)
        if _listing_status(model) != "listed":
            raise BusinessException("模型已下架，不能添加", BizCode.STATE_CONFLICT)
        lifecycle = _metadata(model).get("lifecycle")
        lifecycle_unavailable = isinstance(lifecycle, dict) and (
            lifecycle.get("phase") == "retired" or lifecycle.get("is_callable") is False
        )
        if (
            bool(getattr(model, "is_deprecated", False))
            or lifecycle_unavailable
            or getattr(model, "upstream_missing_at", None) is not None
        ):
            raise BusinessException("模型当前不可添加", BizCode.STATE_CONFLICT)
        existing = (
            db.query(ModelConfig)
            .filter(
                ModelConfig.tenant_id == tenant_id,
                ModelConfig.model_id == model.id,
                ModelConfig.provider == ModelProvider.SPEEDBEAR.value,
                ModelConfig.channel_id.is_(None),
            )
            .first()
        )
        if existing is not None:
            raise BusinessException("模型已添加", BizCode.RESOURCE_ALREADY_EXISTS)

        config = _build_tenant_platform_config(model, tenant_id=tenant_id)
        db.add(config)
        model.add_count = int(getattr(model, "add_count", 0) or 0) + 1
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            duplicate = (
                db.query(ModelConfig.id)
                .filter(
                    ModelConfig.tenant_id == tenant_id,
                    ModelConfig.model_id == model.id,
                    ModelConfig.provider == ModelProvider.SPEEDBEAR.value,
                    ModelConfig.channel_id.is_(None),
                )
                .first()
            )
            if duplicate:
                raise BusinessException("模型已添加", BizCode.RESOURCE_ALREADY_EXISTS) from exc
            raise
        db.refresh(config)
        invalidate_workspace_model_options((tenant_id,), public_catalog_changed=False)
        return {
            "model_config_id": str(config.id),
            "model_base_id": str(model.id),
            "is_added": True,
            "is_active": bool(config.is_active),
        }

    @staticmethod
    def provision_official_model_for_tenants(
        db: Session,
        model_base_id: uuid.UUID,
        *,
        batch_size: int = 500,
    ) -> int:
        """Backfill an official, listed model to tenants with a platform channel.

        Existing tenant configs are never modified or reactivated. Each batch
        uses one existence query and one bulk insert, then commits separately.
        """
        return ModelPlazaService.provision_official_models_for_tenants(
            db, [model_base_id], batch_size=batch_size
        )

    @staticmethod
    def provision_official_models_for_tenants(
        db: Session,
        model_base_ids: list[uuid.UUID],
        *,
        batch_size: int = 500,
    ) -> int:
        """Backfill official, listed models to tenants with a platform channel.

        Existing tenant configs are never modified or reactivated. Each tenant
        batch uses one existence query and one bulk insert, then commits separately.
        """
        if not model_base_ids:
            return 0
        models = (
            db.query(ModelBase)
            .filter(ModelBase.id.in_(model_base_ids))
            .order_by(ModelBase.id)
            .all()
        )
        models = [model for model in models if _official_model_available(model)]
        if not models:
            return 0
        tenant_rows = (
            db.query(ModelChannel.tenant_id)
            .filter(
                ModelChannel.provider == ModelProvider.SPEEDBEAR.value,
                ModelChannel.source == "platform",
                ModelChannel.is_active.is_(True),
            )
            .distinct()
            .all()
        )
        tenant_ids = sorted({row[0] for row in tenant_rows if row and row[0] is not None}, key=str)
        created = 0
        for offset in range(0, len(tenant_ids), batch_size):
            batch = tenant_ids[offset : offset + batch_size]
            # 与开户、存量补齐按相同次序锁渠道，再复核配置是否已存在。
            batch = [row[0] for row in db.query(ModelChannel.tenant_id).filter(
                ModelChannel.tenant_id.in_(batch),
                ModelChannel.provider == ModelProvider.SPEEDBEAR.value,
                ModelChannel.source == "platform",
                ModelChannel.is_active.is_(True),
                ModelChannel.api_base.is_(None),
                ~ModelChannel.extra.op("?")("revoked"),
            ).order_by(ModelChannel.tenant_id).with_for_update().all()]
            existing = set(
                db.query(ModelConfig.tenant_id, ModelConfig.model_id)
                .filter(
                    ModelConfig.model_id.in_([model.id for model in models]),
                    ModelConfig.tenant_id.in_(batch),
                    ModelConfig.provider == ModelProvider.SPEEDBEAR.value,
                    ModelConfig.channel_id.is_(None),
                )
                .all()
            )
            missing = [
                _build_tenant_platform_config(model, tenant_id=tenant_id)
                for tenant_id in batch
                for model in models
                if (tenant_id, model.id) not in existing
            ]
            if not missing:
                db.commit()
                continue
            db.add_all(missing)
            db.commit()
            created += len(missing)
            invalidated = tuple(sorted({config.tenant_id for config in missing}, key=str))
            invalidate_workspace_model_options(invalidated, public_catalog_changed=False)
        return created

    @staticmethod
    def add_missing_official_models(
        db: Session, tenant_ids: list[uuid.UUID], *, batch_size: int = 200
    ) -> int:
        """调用方已按租户顺序锁定有效平台渠道，配置与渠道在同一事务内提交。"""
        if not tenant_ids:
            return 0
        models = db.query(ModelBase).filter(
            ModelBase.is_official.is_(True),
            ModelBase.listing_status == "listed",
            ModelBase.is_deprecated.is_(False),
        ).order_by(ModelBase.id).all()
        models = [model for model in models if _official_model_available(model)]
        created = 0
        for offset in range(0, len(models), batch_size):
            batch = models[offset : offset + batch_size]
            existing = set(
                db.query(ModelConfig.tenant_id, ModelConfig.model_id).filter(
                    ModelConfig.tenant_id.in_(tenant_ids),
                    ModelConfig.model_id.in_([model.id for model in batch]),
                    ModelConfig.provider == ModelProvider.SPEEDBEAR.value,
                    ModelConfig.channel_id.is_(None),
                ).all()
            )
            missing = [
                _build_tenant_platform_config(model, tenant_id=tenant_id)
                for tenant_id in tenant_ids
                for model in batch
                if (tenant_id, model.id) not in existing
            ]
            if missing:
                db.bulk_save_objects(missing)
                created += len(missing)
        return created

    @staticmethod
    def provision_official_models_for_tenant(
        db: Session, tenant_id: uuid.UUID, *, batch_size: int = 200
    ) -> int:
        """开通与上架共用渠道行锁，不重复写入，也不恢复已停用的配置。"""
        from .platform_channel_service import _locked_channel

        with db.begin():
            channel = _locked_channel(db, tenant_id)
            if (channel is None or not channel.is_active or "revoked" in channel.extra
                    or channel.api_base is not None):
                raise BusinessException("平台渠道不可用", BizCode.FORBIDDEN)
            created = ModelPlazaService.add_missing_official_models(
                db, [tenant_id], batch_size=batch_size
            )
        if created:
            invalidate_workspace_model_options((tenant_id,), public_catalog_changed=False)
        return created

    @staticmethod
    def cancel_added_model(
        db: Session, *, tenant_id: uuid.UUID, model_config_id: uuid.UUID
    ) -> None:
        model_config = (
            db.query(ModelConfig)
            .options(joinedload(ModelConfig.model_base))
            .filter(
                ModelConfig.id == model_config_id,
                ModelConfig.tenant_id == tenant_id,
                ModelConfig.provider == ModelProvider.SPEEDBEAR.value,
                ModelConfig.is_public.is_(False),
                ModelConfig.model_id.is_not(None),
                ModelConfig.channel_id.is_(None),
                ModelConfig.custom_removed_at.is_(None),
            )
            .first()
        )
        if model_config is None:
            raise BusinessException("模型配置不存在", BizCode.MODEL_NOT_FOUND)
        base = model_config.model_base
        if base is not None and bool(getattr(base, "is_official", False)):
            raise BusinessException("官方模型不可取消", BizCode.STATE_CONFLICT)
        snapshot_version = model_config.updated_at
        provider, name = model_config.provider, model_config.name
        impact = collect_model_impact(
            db,
            [model_config.id],
            base_pairs={(provider, name)},
            tenant_id=tenant_id,
        )
        if impact["total"] > 0:
            total = impact["total"]
            raise BusinessException(
                f"模型正被 {total} 处业务引用，无法删除",
                BizCode.RESOURCE_IN_USE,
                context={"impact": impact},
            )
        in_txn = getattr(db, "in_transaction", lambda: False)()
        if in_txn and not any(
            getattr(db, attr, None) for attr in ("new", "dirty", "deleted")
        ):
            db.rollback()
        try:
            with db.begin():
                locked = (
                    db.query(ModelConfig)
                    .options(joinedload(ModelConfig.model_base))
                    .filter(
                        ModelConfig.id == model_config_id,
                        ModelConfig.tenant_id == tenant_id,
                        ModelConfig.provider == ModelProvider.SPEEDBEAR.value,
                        ModelConfig.is_public.is_(False),
                        ModelConfig.model_id.is_not(None),
                        ModelConfig.channel_id.is_(None),
                        ModelConfig.custom_removed_at.is_(None),
                    )
                    .with_for_update(of=ModelConfig)
                    .first()
                )
                if locked is None:
                    raise BusinessException("模型配置不存在", BizCode.MODEL_NOT_FOUND)
                locked_base = locked.model_base
                if locked_base is not None and bool(getattr(locked_base, "is_official", False)):
                    raise BusinessException("官方模型不可取消", BizCode.STATE_CONFLICT)
                if locked.updated_at != snapshot_version:
                    raise BusinessException("模型已变化，请刷新后重试", BizCode.STATE_CONFLICT)
                db.delete(locked)
        except IntegrityError as exc:
            db.rollback()
            raise BusinessException("模型已被引用，不能删除", BizCode.RESOURCE_IN_USE) from exc
        invalidate_workspace_model_options((tenant_id,), public_catalog_changed=False)


__all__ = ["ModelPlazaService"]
