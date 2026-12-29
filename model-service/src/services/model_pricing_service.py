"""Price version lifecycle and effective price lookup."""

from __future__ import annotations

import uuid
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..errors import BizCode, BusinessException
from ..models.model_supply import ModelPriceVersion
from ..models.models_model import ModelBase
from ..utils.datetime_utils import to_timestamp_ms, utcnow_naive
from .model_pricing_rules import (
    currency_of,
    ensure_supported_dimensions,
    format_decimal,
    markup_sale_prices,
    normalize_markup_rate,
    pricing_signature,
    unit_bases_for,
    validate_override_sale_prices,
)


def timestamp_ms_to_utc(value: int, field_name: str) -> datetime:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BusinessException(f"{field_name} 必须是 Unix 毫秒时间戳", BizCode.INVALID_PARAMETER)
    try:
        return datetime.fromtimestamp(value / 1000, tz=UTC).replace(tzinfo=None)
    except (OverflowError, OSError, ValueError) as exc:
        raise BusinessException(
            f"{field_name} 不是有效的 Unix 毫秒时间戳", BizCode.INVALID_PARAMETER
        ) from exc


def _snapshot_matches(existing: ModelPriceVersion, candidate: dict[str, Any]) -> bool:
    if existing.pricing_mode != candidate["pricing_mode"]:
        return False
    if existing.pricing_mode == "markup":
        existing_rate = (
            Decimal(str(existing.markup_rate)) if existing.markup_rate is not None else None
        )
        return existing_rate == candidate.get("markup_rate")
    return pricing_signature(existing.sale_prices) == pricing_signature(
        candidate.get("sale_prices")
    )


def serialize_price_version(row: ModelPriceVersion) -> dict[str, Any]:
    markup_rate = None
    if row.markup_rate is not None:
        markup_rate = format_decimal(Decimal(str(row.markup_rate)), min_places=0, max_places=9)
    return {
        "price_version_id": str(row.id),
        "model_base_id": str(row.model_base_id),
        "version": row.version,
        "billing_type": row.billing_type,
        "pricing_mode": row.pricing_mode,
        "markup_rate": markup_rate,
        "cost_prices": row.cost_prices,
        "sale_prices": row.sale_prices,
        "unit_bases": row.unit_bases or {},
        "currency": row.currency,
        "effective_at": to_timestamp_ms(row.effective_at),
        "finalized_at": to_timestamp_ms(row.finalized_at),
        "created_by": str(row.created_by) if row.created_by else None,
        "created_at": to_timestamp_ms(row.created_at),
        "remark": row.remark,
    }


def _block_override(model: ModelBase) -> None:
    metadata = model.upstream_metadata if isinstance(model.upstream_metadata, dict) else {}
    model.upstream_metadata = {
        **metadata,
        "pricing_valid": False,
        "pricing_error": "override_price_mismatch",
    }


def _clear_override_block(model: ModelBase) -> None:
    metadata = model.upstream_metadata
    if isinstance(metadata, dict) and metadata.get("pricing_error") == "override_price_mismatch":
        model.upstream_metadata = {**metadata, "pricing_valid": True, "pricing_error": None}
        model.updated_at = utcnow_naive()


def _override_cost_change_sale_prices(
    model: ModelBase, current_row: ModelPriceVersion
) -> dict[str, Any]:
    sale_prices = validate_override_sale_prices(
        model.cost_prices or {}, model.billing_type, current_row.sale_prices
    )
    new_units = unit_bases_for(model.cost_prices, model.billing_type)
    old_units = current_row.unit_bases if isinstance(current_row.unit_bases, dict) else {}

    def shape(units: dict[str, Any]) -> dict[str, tuple[Any, Any]]:
        return {
            key: (value.get("unit"), value.get("unit_size"))
            for key, value in units.items()
            if isinstance(value, dict)
        }

    old_shape, new_shape = shape(old_units), shape(new_units)
    if old_shape and any(old_shape.get(key) != value for key, value in new_shape.items()):
        raise BusinessException("售价单位与成本变化不匹配", BizCode.INVALID_PARAMETER)
    if current_row.currency and currency_of(model.cost_prices, current_row.currency) != current_row.currency:
        raise BusinessException("售价币种与成本变化不匹配", BizCode.INVALID_PARAMETER)
    return sale_prices


class ModelPricingService:
    @staticmethod
    def _get_model(db: Session, model_id: uuid.UUID, *, lock: bool = False) -> ModelBase:
        query = db.query(ModelBase).filter(ModelBase.id == model_id)
        if lock:
            query = query.with_for_update()
        model = query.first()
        if not model:
            raise BusinessException("模型目录不存在", BizCode.MODEL_NOT_FOUND)
        return model

    @staticmethod
    def _next_version(db: Session, model_id: uuid.UUID) -> int:
        current = (
            db.query(func.max(ModelPriceVersion.version))
            .filter(ModelPriceVersion.model_base_id == model_id)
            .scalar()
        )
        return int(current or 0) + 1

    @staticmethod
    def _finalize_row(row: ModelPriceVersion, model: ModelBase, now: datetime) -> bool:
        if row.finalized_at is not None:
            return False
        if row.effective_at > now:
            return False
        ensure_supported_dimensions(model.cost_prices, row.billing_type)
        if row.pricing_mode == "markup":
            if row.markup_rate is None:
                raise BusinessException("倍率价格版本缺少 markup_rate", BizCode.INVALID_PARAMETER)
            rate = Decimal(str(row.markup_rate))
            sale_prices = markup_sale_prices(model.cost_prices or {}, rate, model.billing_type)
        elif row.pricing_mode == "override":
            sale_prices = validate_override_sale_prices(
                model.cost_prices or {}, row.billing_type, row.sale_prices
            )
        else:
            raise BusinessException("未知定价模式", BizCode.INVALID_PARAMETER)
        row.cost_prices = deepcopy(model.cost_prices)
        row.cost_synced_at = model.cost_synced_at
        row.sale_prices = sale_prices
        row.unit_bases = unit_bases_for(model.cost_prices, row.billing_type)
        row.currency = currency_of(model.cost_prices, row.currency or "CNY")
        row.finalized_at = now
        return True

    @classmethod
    def finalize_due_for_models(
        cls,
        db: Session,
        models: list[ModelBase],
        *,
        now: datetime | None = None,
        commit: bool = False,
    ) -> bool:
        if not models:
            return False
        current = now or utcnow_naive()
        model_ids = [model.id for model in models]
        pending = (
            db.query(ModelPriceVersion)
            .filter(
                ModelPriceVersion.model_base_id.in_(model_ids),
                ModelPriceVersion.finalized_at.is_(None),
                ModelPriceVersion.effective_at <= current,
            )
            .order_by(ModelPriceVersion.effective_at.asc(), ModelPriceVersion.version.asc())
            .with_for_update()
            .all()
        )
        if not pending:
            return False
        model_map = {model.id: model for model in models}
        changed = False
        for row in pending:
            model = model_map.get(row.model_base_id)
            if model is None:
                continue
            try:
                changed = cls._finalize_row(row, model, current) or changed
            except BusinessException:
                # Keep an invalid plan visible in history; it never becomes effective.
                if row.pricing_mode == "override":
                    _block_override(model)
                    changed = True
                continue
        if changed and commit:
            db.commit()
        return changed

    @classmethod
    def current_versions_for_models(
        cls,
        db: Session,
        models: list[ModelBase],
        *,
        now: datetime | None = None,
        commit: bool = True,
    ) -> dict[uuid.UUID, ModelPriceVersion]:
        if not models:
            return {}
        current = now or utcnow_naive()
        class_model = ModelBase
        latest_id = (
            select(ModelPriceVersion.id)
            .where(
                ModelPriceVersion.model_base_id == class_model.id,
                ModelPriceVersion.billing_type == class_model.billing_type,
                ModelPriceVersion.effective_at <= current,
            )
            .order_by(ModelPriceVersion.effective_at.desc(), ModelPriceVersion.version.desc())
            .limit(1)
            .correlate(class_model)
            .scalar_subquery()
        )
        rows = (
            db.query(ModelPriceVersion)
            .join(class_model, class_model.id == ModelPriceVersion.model_base_id)
            .filter(class_model.id.in_([model.id for model in models]))
            .filter(ModelPriceVersion.id == latest_id)
            .all()
        )
        finalised = False
        by_id = {model.id: model for model in models}
        result: dict[uuid.UUID, ModelPriceVersion] = {}
        for row in rows:
            model = by_id.get(row.model_base_id)
            if model is None:
                continue
            if row.finalized_at is None:
                try:
                    finalised = cls._finalize_row(row, model, current) or finalised
                except BusinessException:
                    if row.pricing_mode == "override":
                        _block_override(model)
                        finalised = True
                    continue
            if row.finalized_at is not None:
                result[row.model_base_id] = row
        if finalised and commit:
            db.commit()
        return result

    @classmethod
    def create_price(
        cls,
        db: Session,
        *,
        model_id: uuid.UUID,
        pricing_mode: str,
        markup_rate: Any,
        sale_prices: Any,
        effective_at_ms: int,
        actor_id: uuid.UUID | None,
        remark: str | None = None,
    ) -> ModelPriceVersion:
        if pricing_mode not in {"markup", "override"}:
            raise BusinessException(
                "pricing_mode 只能是 markup 或 override", BizCode.INVALID_PARAMETER
            )
        model = cls._get_model(db, model_id, lock=True)
        ensure_supported_dimensions(model.cost_prices, model.billing_type)
        now = utcnow_naive()
        effective_at = timestamp_ms_to_utc(effective_at_ms, "effective_at")
        cls.finalize_due_for_models(db, [model], now=now)

        candidate: dict[str, Any]
        if pricing_mode == "markup":
            if sale_prices not in (None, {}):
                raise BusinessException(
                    "倍率模式不能同时提交 sale_prices", BizCode.INVALID_PARAMETER
                )
            rate, _rate_text = normalize_markup_rate(markup_rate)
            immediate = effective_at <= now
            candidate = {
                "pricing_mode": "markup",
                "markup_rate": rate,
                "cost_prices": deepcopy(model.cost_prices) if immediate else None,
                "cost_synced_at": model.cost_synced_at if immediate else None,
                "sale_prices": markup_sale_prices(model.cost_prices or {}, rate, model.billing_type)
                if immediate
                else None,
                "unit_bases": unit_bases_for(model.cost_prices, model.billing_type),
                "currency": currency_of(model.cost_prices),
                "effective_at": effective_at,
                "finalized_at": now if immediate else None,
            }
        else:
            if markup_rate not in (None, ""):
                raise BusinessException("单独定价不能提交 markup_rate", BizCode.INVALID_PARAMETER)
            validated_sale = validate_override_sale_prices(
                model.cost_prices or {}, model.billing_type or "", sale_prices
            )
            immediate = effective_at <= now
            candidate = {
                "pricing_mode": "override",
                "markup_rate": None,
                "cost_prices": deepcopy(model.cost_prices) if immediate else None,
                "cost_synced_at": model.cost_synced_at if immediate else None,
                "sale_prices": validated_sale,
                "unit_bases": unit_bases_for(model.cost_prices, model.billing_type),
                "currency": currency_of(model.cost_prices),
                "effective_at": effective_at,
                "finalized_at": now if immediate else None,
            }

        existing = (
            db.query(ModelPriceVersion)
            .filter(
                ModelPriceVersion.model_base_id == model.id,
                ModelPriceVersion.billing_type == model.billing_type,
                ModelPriceVersion.effective_at == effective_at,
            )
            .first()
        )
        if existing is not None:
            if _snapshot_matches(existing, candidate):
                return existing
            raise BusinessException("该生效时间已有不同报价，请刷新后重试", BizCode.STATE_CONFLICT)

        version = cls._next_version(db, model.id)
        row = ModelPriceVersion(
            model_base_id=model.id,
            version=version,
            billing_type=model.billing_type,
            created_by=actor_id,
            remark=remark,
            **candidate,
        )
        _clear_override_block(model)
        db.add(row)
        try:
            db.commit()
        except Exception:
            db.rollback()
            raise
        db.refresh(row)
        return row

    @classmethod
    def record_cost_change(
        cls, db: Session, model: ModelBase, *, now: datetime | None = None
    ) -> ModelPriceVersion | None:
        """Create a new current version after sync changes a model cost.

        Callers finalize due plans using the old cost before replacing
        ``model.cost_prices``. This method then preserves override sale prices
        and recomputes markup sale prices for the new cost.
        """
        current = now or utcnow_naive()
        ensure_supported_dimensions(model.cost_prices, model.billing_type)
        current_row = (
            db.query(ModelPriceVersion)
            .filter(
                ModelPriceVersion.model_base_id == model.id,
                ModelPriceVersion.billing_type == model.billing_type,
                ModelPriceVersion.finalized_at.isnot(None),
                ModelPriceVersion.effective_at <= current,
            )
            .order_by(ModelPriceVersion.effective_at.desc(), ModelPriceVersion.version.desc())
            .first()
        )
        if current_row is None:
            return None
        effective_at = current
        if current_row.effective_at >= effective_at:
            effective_at = current_row.effective_at + timedelta(microseconds=1)
        finalized_at = max(current, effective_at)
        version = cls._next_version(db, model.id)
        if current_row.pricing_mode == "markup":
            rate = Decimal(str(current_row.markup_rate))
            sale_prices = markup_sale_prices(model.cost_prices or {}, rate, model.billing_type)
        else:
            try:
                sale_prices = _override_cost_change_sale_prices(model, current_row)
            except BusinessException:
                _block_override(model)
                return None
        row = ModelPriceVersion(
            model_base_id=model.id,
            version=version,
            billing_type=model.billing_type,
            pricing_mode=current_row.pricing_mode,
            markup_rate=current_row.markup_rate,
            cost_prices=deepcopy(model.cost_prices),
            cost_synced_at=model.cost_synced_at,
            sale_prices=sale_prices,
            unit_bases=unit_bases_for(model.cost_prices, model.billing_type),
            currency=currency_of(model.cost_prices, current_row.currency or "CNY"),
            effective_at=effective_at,
            finalized_at=finalized_at,
            created_by=None,
            remark="cost sync",
        )
        db.add(row)
        return row

    @classmethod
    def record_cost_changes_batch(
        cls,
        db: Session,
        models: list[ModelBase],
        current_versions: dict[uuid.UUID, ModelPriceVersion],
        *,
        now: datetime | None = None,
    ) -> list[ModelPriceVersion]:
        if not models:
            return []
        current = now or utcnow_naive()
        model_ids = [model.id for model in models]
        max_rows = (
            db.query(ModelPriceVersion.model_base_id, func.max(ModelPriceVersion.version))
            .filter(ModelPriceVersion.model_base_id.in_(model_ids))
            .group_by(ModelPriceVersion.model_base_id)
            .all()
        )
        max_versions = {row[0]: int(row[1] or 0) for row in max_rows}
        created: list[ModelPriceVersion] = []
        for model in models:
            current_row = current_versions.get(model.id)
            if current_row is None or not model.cost_prices:
                continue
            effective_at = current
            if current_row.effective_at >= effective_at:
                effective_at = current_row.effective_at + timedelta(microseconds=1)
            finalized_at = max(current, effective_at)
            if current_row.pricing_mode == "markup":
                rate = Decimal(str(current_row.markup_rate))
                sale_prices = markup_sale_prices(model.cost_prices, rate, model.billing_type)
            else:
                try:
                    sale_prices = _override_cost_change_sale_prices(model, current_row)
                except BusinessException:
                    _block_override(model)
                    continue
            version = max_versions.get(model.id, 0) + 1
            row = ModelPriceVersion(
                model_base_id=model.id,
                version=version,
                billing_type=model.billing_type,
                pricing_mode=current_row.pricing_mode,
                markup_rate=current_row.markup_rate,
                cost_prices=deepcopy(model.cost_prices),
                cost_synced_at=model.cost_synced_at,
                sale_prices=sale_prices,
                unit_bases=unit_bases_for(model.cost_prices, model.billing_type),
                currency=currency_of(model.cost_prices, current_row.currency or "CNY"),
                effective_at=effective_at,
                finalized_at=finalized_at,
                created_by=None,
                remark="cost sync",
            )
            db.add(row)
            max_versions[model.id] = version
            created.append(row)
        return created

    @classmethod
    def list_history(
        cls, db: Session, *, model_id: uuid.UUID, page: int, pagesize: int
    ) -> dict[str, Any]:
        model = cls._get_model(db, model_id)
        cls.finalize_due_for_models(db, [model], commit=True)
        query = db.query(ModelPriceVersion).filter(ModelPriceVersion.model_base_id == model.id)
        total = query.count()
        rows = (
            query.order_by(ModelPriceVersion.effective_at.desc(), ModelPriceVersion.version.desc())
            .offset((page - 1) * pagesize)
            .limit(pagesize)
            .all()
        )
        return {
            "items": [serialize_price_version(row) for row in rows],
            "page": {
                "page": page,
                "pagesize": pagesize,
                "total": total,
                "hasnext": page * pagesize < total,
            },
        }

    @classmethod
    def effective_price(
        cls,
        db: Session,
        *,
        model_id: uuid.UUID,
        billing_type: str,
        at_ms: int,
    ) -> dict[str, Any]:
        model = cls._get_model(db, model_id)
        metadata = model.upstream_metadata if isinstance(model.upstream_metadata, dict) else {}
        if metadata.get("pricing_valid") is False:
            raise BusinessException("模型当前定价无效", BizCode.MODEL_CONFIG_INVALID)
        cls.finalize_due_for_models(db, [model], commit=True)
        at = timestamp_ms_to_utc(at_ms, "at")
        # Pick the latest effective version first; a failed finalization must
        # not silently fall back to an older finalized price.
        row = (
            db.query(ModelPriceVersion)
            .filter(
                ModelPriceVersion.model_base_id == model.id,
                ModelPriceVersion.billing_type == billing_type,
                ModelPriceVersion.effective_at <= at,
            )
            .order_by(ModelPriceVersion.effective_at.desc(), ModelPriceVersion.version.desc())
            .first()
        )
        if row is None or row.finalized_at is None or row.sale_prices is None:
            raise BusinessException("当前生效报价不可用", BizCode.MODEL_CONFIG_INVALID)
        return {
            "model_base_id": str(model.id),
            "price_version_id": str(row.id),
            "billing_type": row.billing_type,
            "currency": row.currency,
            "effective_at": to_timestamp_ms(row.effective_at),
            "unit_bases": row.unit_bases or {},
            "sale_prices": row.sale_prices,
        }


__all__ = [
    "ModelPricingService",
    "serialize_price_version",
    "timestamp_ms_to_utc",
]
