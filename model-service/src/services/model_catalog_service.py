"""SpeedBear catalog synchronization and TE model directory queries."""

from __future__ import annotations

import logging
import uuid
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import and_, case, func, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..errors import BizCode, BusinessException
from ..infrastructure.redis_cache import (
    invalidate_runtime_model_info_batch,
    invalidate_workspace_model_options,
)
from ..models.model_supply import ModelCatalogSyncItem, ModelCatalogSyncJob, ModelPriceVersion
from ..models.models_model import ModelBase, ModelConfig, ModelType
from ..sensitive import SensitiveDataFilter
from ..utils.datetime_utils import to_timestamp_ms, utcnow_naive
from .enterprise_loader import get_platform_semantics
from .model_feature_rules import normalize_features
from .model_pricing_rules import (
    currency_of,
    ensure_supported_dimensions,
    format_decimal,
    markup_sale_prices,
    parse_decimal,
    pricing_signature,
    sale_price_schema,
    unit_bases_for,
)
from .model_pricing_service import (
    ModelPricingService,
    timestamp_ms_to_utc,
)

logger = logging.getLogger(__name__)

PROVIDER_SPEEDBEAR = "speedbear"
CATALOG_MAX_ITEMS = 2000
SYNC_LEASE_SECONDS = 180
TERMINAL_JOB_STATUSES = frozenset({"succeeded", "failed"})

_TYPE_BY_CATEGORY = {
    "chat": ModelType.LLM.value,
    "llm": ModelType.LLM.value,
    "text": ModelType.LLM.value,
    "completion": ModelType.LLM.value,
    "omni": ModelType.LLM.value,
    "embedding": ModelType.EMBEDDING.value,
    "rerank": ModelType.RERANK.value,
    "asr": ModelType.ASR.value,
    "speech_recognition": ModelType.ASR.value,
    "speech_to_text": ModelType.ASR.value,
    "image": ModelType.IMAGE.value,
    "image_generation": ModelType.IMAGE.value,
    "text_to_image": ModelType.IMAGE.value,
    "video": ModelType.VIDEO.value,
    "video_generation": ModelType.VIDEO.value,
    "text_to_video": ModelType.VIDEO.value,
}

_FEATURE_BY_TAG = {
    "tools": "function_call",
    "tool_calling": "function_call",
    "function_call": "function_call",
    "function_calling": "function_call",
    "reasoning": "thinking",
    "thinking": "thinking",
    "thinking_only": "thinking_only",
    "structured_output": "json_output",
    "json_output": "json_output",
    "json_schema": "json_output",
}

_ALLOWED_MODALITIES = frozenset({"text", "image", "audio", "video"})


@dataclass(frozen=True)
class PreparedCatalogEntry:
    upstream_catalog_id: uuid.UUID
    name: str
    type: str | None
    vendor: str | None
    is_official: bool
    billing_type: str | None
    cost_prices: dict[str, Any] | None
    context_length: int | None
    max_output_tokens: int | None
    logo: str | None
    description: str | None
    tags: list[str]
    input_modalities: list[str]
    output_modalities: list[str]
    features: list[str]
    is_omni: bool
    metadata: dict[str, Any]
    blocking_error: str | None = None


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        text = str(item).strip()
        if text and text not in result:
            result.append(text)
    return result


def _normalize_modalities(values: list[str]) -> list[str]:
    return [item.lower() for item in values if item.lower() in _ALLOWED_MODALITIES]


def _map_model_type(category: Any, billing_type: Any) -> str | None:
    category_text = str(category or "").strip().lower()
    if category_text in _TYPE_BY_CATEGORY:
        return _TYPE_BY_CATEGORY[category_text]
    billing_text = str(billing_type or "").strip().lower()
    if billing_text in {"embedding", "rerank", "asr", "image", "video"}:
        return billing_text
    return None


def _mapped_features(tags: list[str]) -> list[str]:
    result: list[str] = []
    for tag in tags:
        mapped = _FEATURE_BY_TAG.get(tag.strip().lower())
        if mapped and mapped not in result:
            result.append(mapped)
    return normalize_features(result)


def _default_modalities(model_type: str | None) -> tuple[list[str], list[str]]:
    if model_type == ModelType.ASR.value:
        return ["audio"], ["text"]
    if model_type == ModelType.IMAGE.value:
        return ["text"], ["image"]
    if model_type == ModelType.VIDEO.value:
        return ["text", "image"], ["video"]
    return ["text"], ["text"]


def _validate_pricing(
    raw_pricing: Any, item_billing_type: str | None
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    if raw_pricing is None:
        return None, None, "pricing_missing"
    if not isinstance(raw_pricing, dict) or not raw_pricing:
        return None, None, "pricing_invalid"
    pricing = dict(raw_pricing)
    pricing_billing_type = str(pricing.get("billing_type") or "").strip().lower() or None
    if item_billing_type and pricing_billing_type and item_billing_type != pricing_billing_type:
        return None, item_billing_type, "billing_type_mismatch"
    billing_type = item_billing_type or pricing_billing_type
    try:
        ensure_supported_dimensions(pricing, billing_type)
    except BusinessException as exc:
        return None, billing_type, exc.message
    return pricing, billing_type, None


def _prepare_entry(item: dict[str, Any], index: int) -> PreparedCatalogEntry:
    raw_id = item.get("id")
    upstream_id = _uuid_or_none(raw_id)
    if upstream_id is None:
        raise ValueError(f"data.items[{index}].id 不是有效 UUID")
    name = str(item.get("model_id") or "").strip()
    if not name:
        raise ValueError(f"data.items[{index}] 缺少 model_id")

    vendor_raw = item.get("vendor")
    vendor = str(vendor_raw).strip() if vendor_raw is not None else None
    if vendor == "":
        vendor = None
    is_official = vendor == "redbear"
    raw_billing = str(item.get("billing_type") or "").strip().lower() or None
    model_type = _map_model_type(item.get("category"), raw_billing)
    cost_prices, billing_type, pricing_error = _validate_pricing(item.get("pricing"), raw_billing)
    if pricing_error is None and cost_prices is not None:
        billing_type = str(cost_prices.get("billing_type") or billing_type or "").lower() or None

    limit = item.get("limit") if isinstance(item.get("limit"), dict) else {}
    modalities = item.get("modalities") if isinstance(item.get("modalities"), dict) else {}
    raw_tags = _string_list(item.get("capability_tags"))
    default_input, default_output = _default_modalities(model_type)
    input_modalities = _normalize_modalities(_string_list(modalities.get("input"))) or default_input
    output_modalities = (
        _normalize_modalities(_string_list(modalities.get("output"))) or default_output
    )
    display_name = str(item.get("model_name") or "").strip() or None
    lifecycle = item.get("lifecycle") if isinstance(item.get("lifecycle"), dict) else None
    features = _mapped_features(raw_tags)
    metadata = {
        "display_name": display_name,
        "category": item.get("category"),
        "provider_type": item.get("provider_type"),
        "display_protocol": item.get("display_protocol"),
        "capability_tags": raw_tags,
        "lifecycle": lifecycle,
        "upstream_updated_at": item.get("updated_at"),
        "pricing_valid": pricing_error is None,
        "pricing_error": pricing_error,
    }
    blocking_error = None
    if model_type is None:
        blocking_error = "unsupported_model_type"
    return PreparedCatalogEntry(
        upstream_catalog_id=upstream_id,
        name=name,
        type=model_type,
        vendor=vendor,
        is_official=is_official,
        billing_type=billing_type,
        cost_prices=cost_prices,
        context_length=_positive_int(limit.get("context")),
        max_output_tokens=_positive_int(limit.get("output")),
        logo=str(item.get("icon_url") or "").strip() or None,
        description=str(item.get("description") or "").strip() or None,
        tags=_string_list(item.get("domain_tags")),
        input_modalities=input_modalities,
        output_modalities=output_modalities,
        features=features,
        is_omni=str(item.get("category") or "").strip().lower() == "omni",
        metadata=metadata,
        blocking_error=blocking_error,
    )


def prepare_catalog(payload: Any) -> list[PreparedCatalogEntry]:
    if not isinstance(payload, dict):
        raise ValueError("上游目录响应不是对象")
    total = payload.get("total")
    items = payload.get("items")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise ValueError("上游目录缺少有效 total")
    if not isinstance(items, list):
        raise ValueError("上游目录缺少 items 列表")
    if len(items) != total:
        raise ValueError("上游目录 total 与 items 数量不一致")
    if total > CATALOG_MAX_ITEMS:
        raise ValueError(f"上游目录超过容量上限 {CATALOG_MAX_ITEMS}")
    seen_ids: set[uuid.UUID] = set()
    seen_names: set[str] = set()
    entries: list[PreparedCatalogEntry] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"data.items[{index}] 不是对象")
        entry = _prepare_entry(item, index)
        if entry.upstream_catalog_id in seen_ids:
            raise ValueError(f"上游目录 UUID 重复: {entry.upstream_catalog_id}")
        if entry.name in seen_names:
            raise ValueError(f"上游模型调用名重复: {entry.name}")
        seen_ids.add(entry.upstream_catalog_id)
        seen_names.add(entry.name)
        entries.append(entry)
    return entries


def _metadata(model: Any) -> dict[str, Any]:
    value = getattr(model, "upstream_metadata", None)
    return dict(value) if isinstance(value, dict) else {}


def _display_name(model: Any) -> str:
    metadata = _metadata(model)
    return str(metadata.get("display_name") or getattr(model, "name", "") or "")


def _listing_status(model: Any) -> str:
    return str(getattr(model, "listing_status", "not_listed") or "not_listed")


def _markup_rate_text(value: Any) -> str | None:
    if value is None:
        return None
    return format_decimal(Decimal(str(value)), min_places=0, max_places=9)


def serialize_catalog_model(
    model: ModelBase, price_version: ModelPriceVersion | None = None
) -> dict[str, Any]:
    metadata = _metadata(model)
    try:
        price_schema = sale_price_schema(getattr(model, "cost_prices", None), getattr(model, "billing_type", None))
    except BusinessException:
        price_schema = None
    return {
        "model_base_id": str(model.id),
        "name": model.name,
        "display_name": _display_name(model),
        "description": getattr(model, "description", None),
        "logo": getattr(model, "logo", None),
        "tags": list(getattr(model, "tags", None) or []),
        "type": model.type,
        "vendor": getattr(model, "upstream_provider", None),
        "provider_type": metadata.get("provider_type"),
        "display_protocol": metadata.get("display_protocol"),
        "is_official": bool(getattr(model, "is_official", False)),
        "is_deprecated": bool(getattr(model, "is_deprecated", False)),
        "listing_status": _listing_status(model),
        "upstream_missing_at": to_timestamp_ms(getattr(model, "upstream_missing_at", None)),
        "listing_block_reason": _listing_block_reason(model, price_version),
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
        "cost_prices": getattr(model, "cost_prices", None),
        "sale_price_schema": price_schema,
        "sale_prices": price_version.sale_prices if price_version else None,
        "unit_bases": (price_version.unit_bases if price_version else None),
        "currency": (price_version.currency if price_version else None),
        "published_at": to_timestamp_ms(getattr(model, "published_at", None)),
        "created_at": to_timestamp_ms(getattr(model, "created_at", None)),
        "updated_at": to_timestamp_ms(
            getattr(model, "updated_at", None) or getattr(model, "created_at", None)
        ),
        "lifecycle": metadata.get("lifecycle"),
    }


def _listing_block_reason(
    model: ModelBase, price_version: ModelPriceVersion | None
) -> str | None:
    if _listing_status(model) == "listed":
        return None
    error = ModelCatalogService._listing_eligibility_error(model)
    if error is None:
        error = ModelCatalogService._listing_price_error(model, price_version)
    return error.message if error is not None else None


def _mark_catalog_offline(model: ModelBase, now: datetime) -> bool:
    """Upstream removed/retired model: unlist and deprecate it automatically."""

    changed = False
    if _listing_status(model) != "not_listed":
        model.listing_status = "not_listed"
        changed = True
    if not bool(getattr(model, "is_deprecated", False)):
        model.is_deprecated = True
        changed = True
    if changed:
        model.updated_at = now
    return changed


def _invalidate_catalog_runtime_caches(
    db: Session, model_ids: set[uuid.UUID]
) -> None:
    if not model_ids:
        return
    try:
        rows = (
            db.query(ModelConfig.id, ModelConfig.tenant_id)
            .filter(ModelConfig.model_id.in_(list(model_ids)))
            .all()
        )
        config_ids = [row[0] for row in rows]
        if not config_ids:
            return
        invalidate_runtime_model_info_batch(config_ids)
        by_tenant: dict[uuid.UUID, list[uuid.UUID]] = {}
        for config_id, tenant_id in rows:
            if tenant_id is not None:
                by_tenant.setdefault(tenant_id, []).append(config_id)
        for tenant_id, ids in by_tenant.items():
            invalidate_runtime_model_info_batch(ids, tenant_id)
    except Exception:
        logger.warning("Catalog sync runtime cache invalidation failed", exc_info=True)


def _entry_signature(entry: PreparedCatalogEntry) -> dict[str, Any]:
    metadata = entry.metadata
    return {
        "name": entry.name,
        "type": entry.type,
        "description": entry.description,
        "logo": entry.logo,
        "tags": entry.tags,
        "input_modalities": entry.input_modalities,
        "output_modalities": entry.output_modalities,
        "features": list(entry.features),
        "is_omni": entry.is_omni,
        "is_official": entry.is_official,
        "billing_type": entry.billing_type,
        "context_length": entry.context_length,
        "max_output_tokens": entry.max_output_tokens,
        "cost_prices": pricing_signature(entry.cost_prices),
        "pricing_valid": metadata.get("pricing_valid"),
        "pricing_error": metadata.get("pricing_error"),
        "display_name": metadata.get("display_name"),
        "category": metadata.get("category"),
        "provider_type": metadata.get("provider_type"),
        "display_protocol": metadata.get("display_protocol"),
        "capability_tags": metadata.get("capability_tags"),
        "lifecycle": metadata.get("lifecycle"),
    }


def _model_signature(model: Any) -> dict[str, Any]:
    metadata = _metadata(model)
    return {
        "name": model.name,
        "type": model.type,
        "description": getattr(model, "description", None),
        "logo": getattr(model, "logo", None),
        "tags": list(getattr(model, "tags", None) or []),
        "input_modalities": list(getattr(model, "input_modalities", None) or []),
        "output_modalities": list(getattr(model, "output_modalities", None) or []),
        "features": list(getattr(model, "features", None) or []),
        "is_omni": bool(getattr(model, "is_omni", False)),
        "is_official": bool(getattr(model, "is_official", False)),
        "billing_type": getattr(model, "billing_type", None),
        "context_length": getattr(model, "context_length", None),
        "max_output_tokens": getattr(model, "max_output_tokens", None),
        "cost_prices": pricing_signature(getattr(model, "cost_prices", None)),
        "pricing_valid": metadata.get("pricing_valid", bool(getattr(model, "cost_prices", None))),
        "pricing_error": metadata.get("pricing_error"),
        "display_name": metadata.get("display_name"),
        "category": metadata.get("category"),
        "provider_type": metadata.get("provider_type"),
        "display_protocol": metadata.get("display_protocol"),
        "capability_tags": metadata.get("capability_tags"),
        "lifecycle": metadata.get("lifecycle"),
    }


def _projected_sale_prices(
    model: ModelBase, current_version: ModelPriceVersion | None
) -> dict[str, Any] | None:
    if current_version is None:
        return None
    if current_version.pricing_mode == "override":
        return current_version.sale_prices
    if current_version.pricing_mode == "markup" and model.cost_prices:
        from .model_pricing_rules import markup_sale_prices

        return markup_sale_prices(
            model.cost_prices,
            parse_decimal(current_version.markup_rate, "markup_rate", allow_zero=False),
            model.billing_type,
        )
    return None


def _model_snapshot(model: Any, current_version: ModelPriceVersion | None) -> dict[str, Any]:
    metadata = _metadata(model)
    return {
        "name": model.name,
        "display_name": metadata.get("display_name"),
        "type": model.type,
        "vendor": getattr(model, "upstream_provider", None),
        "is_official": bool(getattr(model, "is_official", False)),
        "listing_status": _listing_status(model),
        "context_length": getattr(model, "context_length", None),
        "max_output_tokens": getattr(model, "max_output_tokens", None),
        "billing_type": getattr(model, "billing_type", None),
        "cost_prices": getattr(model, "cost_prices", None),
        "sale_prices": current_version.sale_prices if current_version else None,
        "lifecycle": metadata.get("lifecycle"),
    }


def _entry_snapshot(
    entry: PreparedCatalogEntry, price_version: ModelPriceVersion | None
) -> dict[str, Any]:
    return {
        "name": entry.name,
        "display_name": entry.metadata.get("display_name"),
        "type": entry.type,
        "vendor": entry.vendor,
        "is_official": entry.is_official,
        "billing_type": entry.billing_type,
        "context_length": entry.context_length,
        "max_output_tokens": entry.max_output_tokens,
        "cost_prices": entry.cost_prices,
        "sale_prices": price_version.sale_prices if price_version else None,
        "lifecycle": entry.metadata.get("lifecycle"),
        "pricing_error": entry.metadata.get("pricing_error"),
    }


def _sync_platform_config_capabilities(db: Session, models: list[ModelBase]) -> None:
    """Mirror catalog fields to platform configs read directly by sibling services."""
    if not models:
        return
    ids = [model.id for model in models]
    values: dict[str, Any] = {
        "name": case({model.id: model.name for model in models}, value=ModelConfig.model_id),
        "display_name": case(
            {model.id: _display_name(model) for model in models}, value=ModelConfig.model_id
        ),
        "type": case({model.id: model.type for model in models}, value=ModelConfig.model_id),
        "logo": case(
            {model.id: getattr(model, "logo", None) for model in models}, value=ModelConfig.model_id
        ),
        "description": case(
            {model.id: getattr(model, "description", None) for model in models},
            value=ModelConfig.model_id,
        ),
        "capability": case(
            {model.id: list(model.capability or []) for model in models},
            value=ModelConfig.model_id,
        ),
        "is_omni": case(
            {model.id: bool(getattr(model, "is_omni", False)) for model in models},
            value=ModelConfig.model_id,
        ),
        "features": case(
            {model.id: list(model.features or []) for model in models},
            value=ModelConfig.model_id,
        ),
        "input_modalities": case(
            {model.id: list(model.input_modalities or []) for model in models},
            value=ModelConfig.model_id,
        ),
        "output_modalities": case(
            {model.id: list(model.output_modalities or []) for model in models},
            value=ModelConfig.model_id,
        ),
    }
    db.execute(
        update(ModelConfig)
        .where(
            ModelConfig.model_id.in_(ids),
            ModelConfig.provider == PROVIDER_SPEEDBEAR,
            ModelConfig.channel_id.is_(None),
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )


def _apply_entry_to_model(model: ModelBase, entry: PreparedCatalogEntry, now: datetime) -> None:
    model.name = entry.name
    model.type = entry.type or model.type
    model.description = entry.description
    model.logo = entry.logo
    model.tags = list(entry.tags)
    model.input_modalities = list(entry.input_modalities)
    model.output_modalities = list(entry.output_modalities)
    model.features = list(entry.features)
    model.is_omni = entry.is_omni
    model.is_official = entry.is_official
    model.upstream_provider = entry.vendor
    model.billing_type = entry.billing_type
    model.cost_prices = entry.cost_prices
    model.cost_synced_at = now
    model.upstream_metadata = dict(entry.metadata)
    model.context_length = entry.context_length
    model.max_output_tokens = entry.max_output_tokens
    model.upstream_missing_at = None
    model.updated_at = now


class ModelCatalogService:
    @staticmethod
    def list_models(
        db: Session,
        *,
        page: int,
        pagesize: int,
        keyword: str | None = None,
        listing_status: str | None = None,
    ) -> dict[str, Any]:
        if listing_status not in (None, "listed", "not_listed"):
            raise BusinessException(
                "listing_status 只能是 listed 或 not_listed", BizCode.INVALID_PARAMETER
            )
        query = db.query(ModelBase).filter(
            or_(ModelBase.provider == PROVIDER_SPEEDBEAR, ModelBase.upstream_catalog_id.isnot(None))
        )
        if listing_status:
            query = query.filter(ModelBase.listing_status == listing_status)
        if keyword and keyword.strip():
            pattern = f"%{keyword.strip()}%"
            query = query.filter(
                func.coalesce(
                    ModelBase.upstream_metadata["display_name"].as_string(),
                    ModelBase.name,
                    "",
                ).ilike(pattern)
            )
        total = query.count()
        rows = (
            query.order_by(
                ModelBase.updated_at.desc().nullslast(),
                ModelBase.created_at.desc().nullslast(),
                ModelBase.id.asc(),
            )
            .offset((page - 1) * pagesize)
            .limit(pagesize)
            .all()
        )
        versions = ModelPricingService.current_versions_for_models(db, rows)
        return {
            "items": [serialize_catalog_model(row, versions.get(row.id)) for row in rows],
            "page": {
                "page": page,
                "pagesize": pagesize,
                "total": total,
                "hasnext": page * pagesize < total,
            },
        }

    @staticmethod
    def get_model_detail(db: Session, model_id: uuid.UUID) -> dict[str, Any]:
        model = db.query(ModelBase).filter(ModelBase.id == model_id).first()
        if not model:
            raise BusinessException("模型目录不存在", BizCode.MODEL_NOT_FOUND)
        versions = ModelPricingService.current_versions_for_models(db, [model])
        version = versions.get(model.id)
        payload = serialize_catalog_model(model, version)
        payload["pricing_mode"] = version.pricing_mode if version else None
        payload["markup_rate"] = _markup_rate_text(version.markup_rate) if version else None
        return payload

    @staticmethod
    def update_metadata(
        db: Session,
        *,
        model_id: uuid.UUID,
        published_at_ms: int | None,
        expected_updated_at_ms: int | None = None,
    ) -> dict[str, Any]:
        model = db.query(ModelBase).filter(ModelBase.id == model_id).with_for_update().first()
        if not model:
            raise BusinessException("模型目录不存在", BizCode.MODEL_NOT_FOUND)
        if (
            expected_updated_at_ms is not None
            and to_timestamp_ms(model.updated_at) != expected_updated_at_ms
        ):
            raise BusinessException("模型目录已更新，请刷新后重试", BizCode.STATE_CONFLICT)
        published_at = (
            timestamp_ms_to_utc(published_at_ms, "published_at")
            if published_at_ms is not None
            else None
        )
        model.published_at = published_at
        now = utcnow_naive()
        if model.updated_at is not None:
            now = max(now, model.updated_at + timedelta(microseconds=1))
        model.updated_at = now
        db.commit()
        db.refresh(model)
        return {
            "model_base_id": str(model.id),
            "published_at": to_timestamp_ms(model.published_at),
            "updated_at": to_timestamp_ms(model.updated_at),
        }

    @staticmethod
    def _upstream_unavailable(model: ModelBase) -> bool:
        lifecycle = _metadata(model).get("lifecycle")
        if not isinstance(lifecycle, dict):
            return False
        return lifecycle.get("phase") == "retired" or lifecycle.get("is_callable") is False

    @staticmethod
    def _listing_eligibility_error(model: ModelBase) -> BusinessException | None:
        if getattr(model, "upstream_missing_at", None) is not None:
            return BusinessException("模型已从上游目录消失，不能上架", BizCode.STATE_CONFLICT)
        if bool(
            getattr(model, "is_deprecated", False)
        ) or ModelCatalogService._upstream_unavailable(model):
            return BusinessException("模型当前不可上架", BizCode.MODEL_DEPRECATED)
        if not getattr(model, "cost_prices", None) or not getattr(model, "billing_type", None):
            return BusinessException("模型缺少有效成本价，不能上架", BizCode.MODEL_CONFIG_INVALID)
        if _metadata(model).get("pricing_valid") is False:
            return BusinessException("模型成本价无效，不能上架", BizCode.MODEL_CONFIG_INVALID)
        from .model_pricing_rules import ensure_supported_dimensions

        try:
            ensure_supported_dimensions(model.cost_prices, model.billing_type)
        except BusinessException as exc:
            return exc
        return None

    @staticmethod
    def _listing_price_error(
        model: ModelBase, current_version: ModelPriceVersion | None
    ) -> BusinessException | None:
        if current_version is None or not current_version.sale_prices:
            return BusinessException("模型缺少当前生效售价，不能上架", BizCode.MODEL_CONFIG_INVALID)
        return None

    @staticmethod
    def set_listing(
        db: Session, *, model_id: uuid.UUID, listing_status: str, actor_id: uuid.UUID
    ) -> dict[str, Any]:
        if listing_status not in {"listed", "not_listed"}:
            raise BusinessException(
                "listing_status 只能是 listed 或 not_listed", BizCode.INVALID_PARAMETER
            )
        model = db.query(ModelBase).filter(ModelBase.id == model_id).with_for_update().first()
        if not model:
            raise BusinessException("模型目录不存在", BizCode.MODEL_NOT_FOUND)
        if _listing_status(model) == listing_status:
            return {
                "model_base_id": str(model.id),
                "listing_status": listing_status,
                "updated_at": to_timestamp_ms(getattr(model, "updated_at", None)),
            }
        now = utcnow_naive()
        if listing_status == "listed":
            eligibility_error = ModelCatalogService._listing_eligibility_error(model)
            if eligibility_error is not None:
                raise eligibility_error
            ModelPricingService.finalize_due_for_models(db, [model], now=now, commit=False)
            versions = ModelPricingService.current_versions_for_models(
                db, [model], now=now, commit=False
            )
            price_error = ModelCatalogService._listing_price_error(
                model, versions.get(model.id)
            )
            if price_error is not None:
                raise price_error
            model.listing_status = "listed"
            model.listed_at = now
            model.listed_by = actor_id
        else:
            model.listing_status = "not_listed"
        model.updated_at = now
        db.commit()
        db.refresh(model)
        updated_at_ms = to_timestamp_ms(model.updated_at)
        invalidate_workspace_model_options((), public_catalog_changed=True)
        if model.listing_status == "listed" and bool(model.is_official):
            try:
                from .model_plaza_service import ModelPlazaService

                ModelPlazaService.provision_official_model_for_tenants(db, model.id)
            except Exception:
                db.rollback()
                logger.exception("Official model provisioning failed for %s", model.id)
        return {
            "model_base_id": str(model.id),
            "listing_status": model.listing_status,
            "updated_at": updated_at_ms,
        }

    @staticmethod
    def batch_set_listing(
        db: Session,
        *,
        model_base_ids: list[uuid.UUID],
        listing_status: str,
        actor_id: uuid.UUID,
    ) -> dict[str, Any]:
        if listing_status not in {"listed", "not_listed"}:
            raise BusinessException(
                "listing_status 只能是 listed 或 not_listed", BizCode.INVALID_PARAMETER
            )
        if not model_base_ids:
            raise BusinessException("至少选择一个模型", BizCode.INVALID_PARAMETER)
        ordered_ids = list(dict.fromkeys(model_base_ids))
        rows = (
            db.query(ModelBase)
            .filter(ModelBase.id.in_(ordered_ids))
            .order_by(ModelBase.id)
            .with_for_update()
            .all()
        )
        by_id = {row.id: row for row in rows}
        now = utcnow_naive()
        versions: dict[uuid.UUID, ModelPriceVersion] = {}
        if listing_status == "listed" and rows:
            ModelPricingService.finalize_due_for_models(db, rows, now=now, commit=False)
            versions = ModelPricingService.current_versions_for_models(
                db, rows, now=now, commit=False
            )
            db.flush()

        items: list[dict[str, Any]] = []
        listed_ids: list[uuid.UUID] = []
        unlisted_ids: list[uuid.UUID] = []
        official_ids: list[uuid.UUID] = []
        for model_id in ordered_ids:
            model = by_id.get(model_id)
            if model is None:
                items.append(
                    _batch_listing_item(
                        model_id,
                        success=False,
                        listing_status=None,
                        updated_at=None,
                        error=BusinessException("模型目录不存在", BizCode.MODEL_NOT_FOUND),
                    )
                )
                continue
            current_status = _listing_status(model)
            current_updated_at = to_timestamp_ms(
                getattr(model, "updated_at", None) or getattr(model, "created_at", None)
            )
            if current_status == listing_status:
                items.append(
                    _batch_listing_item(
                        model_id,
                        success=True,
                        listing_status=current_status,
                        updated_at=current_updated_at,
                    )
                )
                continue
            if listing_status == "listed":
                error = ModelCatalogService._listing_eligibility_error(model)
                if error is None:
                    error = ModelCatalogService._listing_price_error(
                        model, versions.get(model_id)
                    )
                if error is not None:
                    items.append(
                        _batch_listing_item(
                            model_id,
                            success=False,
                            listing_status=current_status,
                            updated_at=current_updated_at,
                            error=error,
                        )
                    )
                    continue
                listed_ids.append(model_id)
                if bool(getattr(model, "is_official", False)):
                    official_ids.append(model_id)
            else:
                unlisted_ids.append(model_id)
            items.append(
                _batch_listing_item(
                    model_id,
                    success=True,
                    listing_status=listing_status,
                    updated_at=to_timestamp_ms(now),
                )
            )

        if listed_ids:
            db.execute(
                update(ModelBase)
                .where(ModelBase.id.in_(listed_ids))
                .values(
                    listing_status="listed",
                    listed_at=now,
                    listed_by=actor_id,
                    updated_at=now,
                )
            )
        if unlisted_ids:
            db.execute(
                update(ModelBase)
                .where(ModelBase.id.in_(unlisted_ids))
                .values(listing_status="not_listed", updated_at=now)
            )
        if listed_ids or unlisted_ids:
            db.commit()
            invalidate_workspace_model_options((), public_catalog_changed=True)
            if official_ids:
                try:
                    from .model_plaza_service import ModelPlazaService

                    db.expire_all()
                    ModelPlazaService.provision_official_models_for_tenants(db, official_ids)
                except Exception:
                    db.rollback()
                    logger.exception(
                        "Official model backfill failed for %s", official_ids
                    )
        succeeded = sum(1 for item in items if item["success"])
        return {
            "items": items,
            "success_count": succeeded,
            "failed_count": len(items) - succeeded,
        }


def serialize_sync_job(job: ModelCatalogSyncJob) -> dict[str, Any]:
    counts = dict(job.counts or {})
    return {
        "job_id": str(job.id),
        "status": job.status,
        "counts": {
            "added": int(counts.get("added", 0)),
            "changed": int(counts.get("changed", 0)),
            "missing": int(counts.get("missing", 0)),
        },
        "started_at": to_timestamp_ms(job.started_at),
        "finished_at": to_timestamp_ms(job.finished_at),
        "error_message": job.error_message,
    }


def _batch_listing_item(
    model_base_id: uuid.UUID,
    *,
    success: bool,
    listing_status: str | None,
    updated_at: int | None,
    error: BusinessException | None = None,
) -> dict[str, Any]:
    error_code = None
    if error is not None:
        error_code = error.code.value if hasattr(error.code, "value") else error.code
    return {
        "model_base_id": str(model_base_id),
        "success": success,
        "listing_status": listing_status,
        "updated_at": updated_at,
        "error_code": error_code,
        "error_message": error.message if error is not None else None,
    }


def _safe_sync_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"SpeedBear 目录读取失败（HTTP {exc.response.status_code}）"
    if isinstance(exc, httpx.HTTPError):
        return f"SpeedBear 目录读取失败（{type(exc).__name__}）"
    if isinstance(exc, RuntimeError):
        return SensitiveDataFilter.filter_string(str(exc))[:500] or "模型目录同步运行环境不可用"
    if isinstance(exc, (BusinessException, ValueError)):
        return SensitiveDataFilter.filter_string(str(exc))[:500]
    return "模型目录同步失败，请稍后重试"


class ModelCatalogSyncService:
    @staticmethod
    def start(db: Session, *, requested_by: uuid.UUID) -> ModelCatalogSyncJob:
        now = utcnow_naive()
        active = (
            db.query(ModelCatalogSyncJob)
            .filter(
                or_(
                    ModelCatalogSyncJob.status == "pending",
                    and_(
                        ModelCatalogSyncJob.status == "running",
                        ModelCatalogSyncJob.lease_until.isnot(None),
                        ModelCatalogSyncJob.lease_until > now,
                    ),
                )
            )
            .order_by(ModelCatalogSyncJob.created_at.desc())
            .first()
        )
        if active is not None:
            return active
        db.query(ModelCatalogSyncJob).filter(
            ModelCatalogSyncJob.status == "running",
            or_(
                ModelCatalogSyncJob.lease_until.is_(None),
                ModelCatalogSyncJob.lease_until <= now,
            ),
        ).update(
            {
                "status": "failed",
                "finished_at": now,
                "error_message": "同步租约已过期",
                "lease_owner": None,
                "lease_until": None,
            },
            synchronize_session=False,
        )
        job = ModelCatalogSyncJob(
            requested_by=requested_by,
            status="pending",
            created_at=now,
            counts={},
        )
        db.add(job)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            active = (
                db.query(ModelCatalogSyncJob)
                .filter(or_(
                    ModelCatalogSyncJob.status == "pending",
                    and_(
                        ModelCatalogSyncJob.status == "running",
                        ModelCatalogSyncJob.lease_until.isnot(None),
                        ModelCatalogSyncJob.lease_until > now,
                    ),
                ))
                .order_by(ModelCatalogSyncJob.created_at.desc())
                .first()
            )
            if active is not None:
                return active
            raise
        db.refresh(job)
        return job

    @staticmethod
    def get_job(db: Session, job_id: uuid.UUID) -> ModelCatalogSyncJob:
        job = db.query(ModelCatalogSyncJob).filter(ModelCatalogSyncJob.id == job_id).first()
        if not job:
            raise BusinessException("同步任务不存在", BizCode.MODEL_NOT_FOUND)
        return job

    @staticmethod
    def get_report(db: Session, *, job_id: uuid.UUID, page: int, pagesize: int) -> dict[str, Any]:
        job = ModelCatalogSyncService.get_job(db, job_id)
        query = db.query(ModelCatalogSyncItem).filter(ModelCatalogSyncItem.job_id == job.id)
        total = query.count()
        rows = (
            query.order_by(ModelCatalogSyncItem.change_type.asc(), ModelCatalogSyncItem.id.asc())
            .offset((page - 1) * pagesize)
            .limit(pagesize)
            .all()
        )
        return {
            "job_id": str(job.id),
            "status": job.status,
            "items": [
                {
                    "upstream_catalog_id": str(row.upstream_catalog_id),
                    "model_base_id": str(row.model_base_id) if row.model_base_id else None,
                    "change_type": row.change_type,
                    "before_snapshot": row.before_snapshot,
                    "after_snapshot": row.after_snapshot,
                }
                for row in rows
            ],
            "page": {
                "page": page,
                "pagesize": pagesize,
                "total": total,
                "hasnext": page * pagesize < total,
            },
        }

    @staticmethod
    def claim_job(db: Session, job_id: uuid.UUID) -> str | None:
        now = utcnow_naive()
        job = (
            db.query(ModelCatalogSyncJob)
            .filter(ModelCatalogSyncJob.id == job_id)
            .with_for_update()
            .first()
        )
        if job is None or job.status in TERMINAL_JOB_STATUSES:
            return None
        if job.status == "running" and job.lease_until is not None and job.lease_until > now:
            return None
        lease_owner = uuid.uuid4().hex
        job.status = "running"
        job.lease_owner = lease_owner
        job.lease_until = now + timedelta(seconds=SYNC_LEASE_SECONDS)
        job.started_at = job.started_at or now
        db.commit()
        return lease_owner

    @staticmethod
    def mark_failed(db: Session, job_id: uuid.UUID, lease_owner: str, message: str) -> None:
        now = utcnow_naive()
        job = (
            db.query(ModelCatalogSyncJob)
            .filter(ModelCatalogSyncJob.id == job_id)
            .with_for_update()
            .first()
        )
        if job is None or job.lease_owner != lease_owner:
            return
        job.status = "failed"
        job.finished_at = now
        job.error_message = message[:500]
        job.lease_owner = None
        job.lease_until = None
        db.commit()

    @staticmethod
    def _new_model(entry: PreparedCatalogEntry, now: datetime) -> ModelBase:
        return ModelBase(
            id=uuid.uuid4(),
            name=entry.name,
            type=entry.type,
            provider=PROVIDER_SPEEDBEAR,
            description=entry.description,
            logo=entry.logo,
            is_deprecated=False,
            is_official=entry.is_official,
            tags=list(entry.tags),
            add_count=0,
            capability=[],
            is_omni=entry.is_omni,
            input_modalities=list(entry.input_modalities),
            output_modalities=list(entry.output_modalities),
            features=list(entry.features),
            upstream_catalog_id=entry.upstream_catalog_id,
            upstream_provider=entry.vendor,
            billing_type=entry.billing_type,
            upstream_metadata=dict(entry.metadata),
            cost_prices=entry.cost_prices,
            cost_synced_at=now,
            listing_status="not_listed",
            upstream_missing_at=None,
            context_length=entry.context_length,
            max_output_tokens=entry.max_output_tokens,
            published_at=None,
            created_at=now,
            updated_at=now,
        )

    @staticmethod
    def _auto_configure_official_models(
        db: Session,
        models: list[ModelBase],
        current_versions: dict[uuid.UUID, ModelPriceVersion],
        *,
        actor_id: uuid.UUID | None,
        now: datetime,
    ) -> bool:
        """Auto-price and auto-list synced official models without overriding manual state."""
        candidates = [
            model
            for model in models
            if model.provider == PROVIDER_SPEEDBEAR
            and bool(getattr(model, "is_official", False))
            and getattr(model, "upstream_catalog_id", None) is not None
        ]
        if not candidates:
            return False
        ids = [model.id for model in candidates]
        priced_ids = {
            row[0]
            for row in db.query(ModelPriceVersion.model_base_id)
            .filter(ModelPriceVersion.model_base_id.in_(ids))
            .distinct()
            .all()
        }
        effective_versions = dict(current_versions)
        rate = Decimal("1")
        for model in candidates:
            if model.id in priced_ids:
                continue
            if ModelCatalogService._listing_eligibility_error(model) is not None:
                continue
            try:
                sale_prices = markup_sale_prices(
                    model.cost_prices or {}, rate, model.billing_type
                )
                unit_bases = unit_bases_for(model.cost_prices, model.billing_type)
                currency = currency_of(model.cost_prices)
            except BusinessException:
                logger.info("Skip official auto pricing for invalid cost model_id=%s", model.id)
                continue
            row = ModelPriceVersion(
                model_base_id=model.id,
                version=1,
                billing_type=model.billing_type,
                pricing_mode="markup",
                markup_rate=rate,
                cost_prices=deepcopy(model.cost_prices),
                cost_synced_at=model.cost_synced_at,
                sale_prices=sale_prices,
                unit_bases=unit_bases,
                currency=currency,
                effective_at=now,
                finalized_at=now,
                created_by=actor_id,
                created_at=now,
                remark="official auto price",
            )
            db.add(row)
            priced_ids.add(model.id)
            effective_versions[model.id] = row

        listed_any = False
        for model in candidates:
            if _listing_status(model) == "listed":
                continue
            if (
                getattr(model, "listed_at", None) is not None
                or getattr(model, "listed_by", None) is not None
            ):
                continue
            if ModelCatalogService._listing_eligibility_error(model) is not None:
                continue
            if (
                ModelCatalogService._listing_price_error(
                    model, effective_versions.get(model.id)
                )
                is not None
            ):
                continue
            model.listing_status = "listed"
            model.listed_at = now
            model.listed_by = actor_id
            model.updated_at = now
            listed_any = True
        return listed_any

    @staticmethod
    def apply_prepared(
        db: Session,
        *,
        job_id: uuid.UUID,
        lease_owner: str,
        entries: list[PreparedCatalogEntry],
    ) -> bool:
        now = utcnow_naive()
        job = (
            db.query(ModelCatalogSyncJob)
            .filter(ModelCatalogSyncJob.id == job_id)
            .with_for_update()
            .first()
        )
        if (
            job is None
            or job.status != "running"
            or job.lease_owner != lease_owner
            or job.lease_until is None
            or job.lease_until <= now
        ):
            return False

        existing_all = (
            db.query(ModelBase)
            .filter(
                or_(
                    ModelBase.provider == PROVIDER_SPEEDBEAR,
                    ModelBase.upstream_catalog_id.isnot(None),
                )
            )
            .order_by(ModelBase.id.asc())
            .with_for_update()
            .all()
        )
        if existing_all and not entries:
            raise ValueError("上游返回异常空目录")

        ModelPricingService.finalize_due_for_models(db, existing_all, now=now)
        current_versions = (
            ModelPricingService.current_versions_for_models(db, existing_all, now=now)
            if existing_all
            else {}
        )

        by_upstream = {
            model.upstream_catalog_id: model
            for model in existing_all
            if model.upstream_catalog_id is not None
        }
        by_pair = {(model.name, model.provider): model for model in existing_all}
        seen_upstream_ids: set[uuid.UUID] = set()
        added = 0
        changed = 0
        missing = 0
        cost_changed_models: list[ModelBase] = []
        official_candidates: list[ModelBase] = []
        mirror_changed_models: list[ModelBase] = []
        state_changed_model_ids: set[uuid.UUID] = set()
        deferred_items: list[dict[str, Any]] = []

        for entry in entries:
            seen_upstream_ids.add(entry.upstream_catalog_id)
            existing = by_upstream.get(entry.upstream_catalog_id)
            if entry.blocking_error:
                changed += 1
                deferred_items.append(
                    {
                        "upstream_catalog_id": entry.upstream_catalog_id,
                        "model_base_id": existing.id if existing else None,
                        "change_type": "changed",
                        "before_snapshot": (
                            _model_snapshot(existing, current_versions.get(existing.id))
                            if existing
                            else None
                        ),
                        "after_snapshot": {"error": entry.blocking_error},
                    }
                )
                continue
            if existing is None:
                conflict = by_pair.get((entry.name, PROVIDER_SPEEDBEAR))
                if conflict is not None:
                    changed += 1
                    deferred_items.append(
                        {
                            "upstream_catalog_id": entry.upstream_catalog_id,
                            "model_base_id": conflict.id,
                            "change_type": "changed",
                            "before_snapshot": _model_snapshot(
                                conflict, current_versions.get(conflict.id)
                            ),
                            "after_snapshot": {"error": "catalog_name_conflict"},
                        }
                    )
                    continue
                model = ModelCatalogSyncService._new_model(entry, now)
                db.add(model)
                if ModelCatalogService._upstream_unavailable(model):
                    _mark_catalog_offline(model, now)
                by_upstream[entry.upstream_catalog_id] = model
                by_pair[(model.name, model.provider)] = model
                if bool(getattr(model, "is_official", False)):
                    official_candidates.append(model)
                added += 1
                deferred_items.append(
                    {
                        "upstream_catalog_id": entry.upstream_catalog_id,
                        "model_base_id": model.id,
                        "change_type": "added",
                        "before_snapshot": None,
                        "after_snapshot": _entry_snapshot(entry, None),
                    }
                )
                continue

            previous_version = current_versions.get(existing.id)
            recovered = getattr(existing, "upstream_missing_at", None) is not None
            has_changed = recovered or _model_signature(existing) != _entry_signature(entry)
            if not has_changed:
                if ModelCatalogService._upstream_unavailable(existing):
                    if _mark_catalog_offline(existing, now):
                        state_changed_model_ids.add(existing.id)
                        existing.updated_at = now
                existing.cost_synced_at = now
                if bool(getattr(existing, "is_official", False)):
                    official_candidates.append(existing)
                continue

            old_cost_signature = pricing_signature(getattr(existing, "cost_prices", None))
            old_billing_type = getattr(existing, "billing_type", None)
            before_snapshot = _model_snapshot(existing, previous_version)
            was_upstream_offline = (
                getattr(existing, "upstream_missing_at", None) is not None
                or ModelCatalogService._upstream_unavailable(existing)
            )
            _apply_entry_to_model(existing, entry, now)
            if ModelCatalogService._upstream_unavailable(existing):
                if _mark_catalog_offline(existing, now):
                    state_changed_model_ids.add(existing.id)
            elif was_upstream_offline and bool(getattr(existing, "is_deprecated", False)):
                existing.is_deprecated = False
                existing.updated_at = now
                state_changed_model_ids.add(existing.id)
            mirror_changed_models.append(existing)
            if bool(getattr(existing, "is_official", False)):
                official_candidates.append(existing)
            cost_changed = old_cost_signature != pricing_signature(entry.cost_prices)
            if (
                cost_changed
                and entry.cost_prices is not None
                and old_billing_type == entry.billing_type
            ):
                cost_changed_models.append(existing)
            after_snapshot = _entry_snapshot(entry, previous_version)
            if previous_version is not None:
                after_snapshot["sale_prices"] = _projected_sale_prices(existing, previous_version)
            changed += 1
            deferred_items.append(
                {
                    "upstream_catalog_id": entry.upstream_catalog_id,
                    "model_base_id": existing.id,
                    "change_type": "changed",
                    "before_snapshot": before_snapshot,
                    "after_snapshot": after_snapshot,
                }
            )

        for model in existing_all:
            if model.upstream_catalog_id is None:
                continue
            if model.upstream_catalog_id in seen_upstream_ids:
                continue
            if getattr(model, "upstream_missing_at", None) is not None:
                if _mark_catalog_offline(model, now):
                    state_changed_model_ids.add(model.id)
                    model.updated_at = now
                continue
            missing += 1
            deferred_items.append(
                {
                    "upstream_catalog_id": model.upstream_catalog_id,
                    "model_base_id": model.id,
                    "change_type": "missing",
                    "before_snapshot": _model_snapshot(model, current_versions.get(model.id)),
                    "after_snapshot": None,
                }
            )
            model.upstream_missing_at = now
            if _mark_catalog_offline(model, now):
                state_changed_model_ids.add(model.id)
            model.updated_at = now

        db.flush()
        _sync_platform_config_capabilities(db, mirror_changed_models)
        ModelPricingService.record_cost_changes_batch(
            db, cost_changed_models, current_versions, now=now
        )
        auto_listed = ModelCatalogSyncService._auto_configure_official_models(
            db,
            official_candidates,
            current_versions,
            actor_id=getattr(job, "requested_by", None),
            now=now,
        )
        official_public_ids = [
            model.id
            for model in official_candidates
            if _listing_status(model) == "listed"
        ]
        db.add_all([ModelCatalogSyncItem(job_id=job.id, **item) for item in deferred_items])
        job.counts = {"added": added, "changed": changed, "missing": missing}
        job.status = "succeeded"
        job.finished_at = now
        job.error_message = None
        job.lease_owner = None
        job.lease_until = None
        db.commit()
        if auto_listed or state_changed_model_ids:
            invalidate_workspace_model_options((), public_catalog_changed=True)
            _invalidate_catalog_runtime_caches(db, state_changed_model_ids)
        if official_public_ids:
            try:
                from .model_plaza_service import ModelPlazaService

                ModelPlazaService.provision_official_models_for_tenants(db, official_public_ids)
            except Exception:
                db.rollback()
                logger.exception(
                    "Official model public config sync failed for %s", official_public_ids
                )
            try:
                from .model_default_service import backfill_default_model_preset

                filled = backfill_default_model_preset(db)
                if filled:
                    logger.info("Default model preset backfilled slots=%s", filled)
            except Exception:
                db.rollback()
                logger.exception("Default model preset backfill failed")
        return True


def run_catalog_sync_job(runtime: Any, job_id: uuid.UUID) -> None:
    lease_owner: str | None = None
    try:
        with runtime.database.sync_session() as db:
            lease_owner = ModelCatalogSyncService.claim_job(db, job_id)
        if lease_owner is None:
            return
        payload = get_platform_semantics().fetch_catalog()
        entries = prepare_catalog(payload)
        with runtime.database.sync_session() as db:
            applied = ModelCatalogSyncService.apply_prepared(
                db, job_id=job_id, lease_owner=lease_owner, entries=entries
            )
        if not applied:
            logger.warning("Catalog sync job %s lost its lease before commit", job_id)
    except Exception as exc:
        message = _safe_sync_error(exc)
        logger.warning("Catalog sync job %s failed: %s", job_id, message, exc_info=True)
        if lease_owner is not None:
            try:
                with runtime.database.sync_session() as db:
                    ModelCatalogSyncService.mark_failed(db, job_id, lease_owner, message)
            except Exception:
                logger.exception("Failed to mark catalog sync job %s as failed", job_id)
