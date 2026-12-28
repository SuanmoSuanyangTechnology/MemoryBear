"""Official SpeedBear models share one public ModelConfig per catalog ModelBase.

Non-official listed models keep the per-tenant ModelConfig add/cancel flow. Official
models are provisioned as a single ``is_public`` row bound to ``model_id`` so all
tenants resolve the same config id; legacy public rows are adopted in place to keep
their historical ids usable.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import current_settings
from ..models.models_model import ModelBase, ModelConfig, ModelProvider
from ..utils.datetime_utils import utcnow_naive
from .model_profile_view import normalize_type

logger = logging.getLogger(__name__)

_PROVIDER = ModelProvider.SPEEDBEAR.value


@dataclass
class OfficialConfigSync:
    created: list[ModelConfig]
    updated: list[ModelConfig]
    deleted_tenant_configs: int


def _display_name(model: ModelBase) -> str:
    metadata = getattr(model, "upstream_metadata", None)
    value = metadata.get("display_name") if isinstance(metadata, dict) else None
    return str(value or getattr(model, "name", "") or "")


def _model_fields(model: ModelBase) -> dict[str, object]:
    return {
        "name": model.name,
        "display_name": _display_name(model),
        "type": normalize_type(model.type),
        "logo": getattr(model, "logo", None),
        "description": getattr(model, "description", None),
        "capability": list(getattr(model, "capability", None) or []),
        "is_omni": bool(getattr(model, "is_omni", False)),
        "input_modalities": list(getattr(model, "input_modalities", None) or []),
        "output_modalities": list(getattr(model, "output_modalities", None) or []),
        "features": list(getattr(model, "features", None) or []),
    }


def _apply_model_fields(config: ModelConfig, model: ModelBase) -> bool:
    changed = False
    target = {
        **_model_fields(model),
        "model_id": model.id,
        "provider": _PROVIDER,
        "channel_id": None,
        "is_public": True,
        "is_composite": False,
        "is_active": True,
    }
    for column, value in target.items():
        if getattr(config, column, None) != value:
            setattr(config, column, value)
            changed = True
    payload = getattr(config, "config", None)
    if isinstance(payload, dict) and "upstream_model_id" in payload:
        # Catalog id is derived from model_id; stale upstream bookkeeping must not
        # participate in future matching.
        config.config = {
            key: value for key, value in payload.items() if key != "upstream_model_id"
        }
        changed = True
    if changed:
        config.updated_at = utcnow_naive()
    return changed


def _model_aliases(row: ModelBase) -> set[str]:
    aliases = {
        str(getattr(row, "name", "") or "").strip().lower(),
        _display_name(row).strip().lower(),
    }
    return {alias for alias in aliases if alias}


def _config_aliases(row: ModelConfig) -> set[str]:
    aliases = {
        str(getattr(row, "name", "") or "").strip().lower(),
        str(getattr(row, "display_name", "") or "").strip().lower(),
    }
    return {alias for alias in aliases if alias}


def _configured_system_tenant() -> uuid.UUID:
    raw = current_settings().speedbear_system_tenant_id
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError, AttributeError):
        return uuid.UUID(int=0)


def _public_config_tenant_id(db: Session) -> uuid.UUID | None:
    """Use the configured system tenant when present, else any existing tenant anchor."""

    configured = _configured_system_tenant()
    result = db.execute(text("SELECT id FROM tenants WHERE id = :id"), {"id": configured})
    if result is None:
        # Test doubles do not execute SQL; keep the configured anchor.
        return configured
    if result.scalar() is not None:
        return configured
    fallback = db.execute(text("SELECT id FROM tenants ORDER BY id LIMIT 1"))
    if fallback is None:
        return configured
    tenant_id = fallback.scalar()
    if tenant_id is None:
        logger.warning("No tenant exists yet; defer official public config creation")
    return tenant_id


def _upstream_ref(config: ModelConfig) -> str | None:
    payload = getattr(config, "config", None)
    if not isinstance(payload, dict):
        return None
    raw = payload.get("upstream_model_id")
    return str(raw).strip().lower() if raw is not None else None


def _is_public_platform_row(row: ModelConfig) -> bool:
    provider = getattr(row, "provider", None)
    provider = str(getattr(provider, "value", provider) or "").lower()
    return (
        provider == _PROVIDER
        and getattr(row, "channel_id", None) is None
        and bool(getattr(row, "is_public", False))
    )


def _new_public_config(model: ModelBase, tenant_id: uuid.UUID) -> ModelConfig:
    now = utcnow_naive()
    return ModelConfig(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        model_id=model.id,
        channel_id=None,
        provider=_PROVIDER,
        is_public=True,
        is_composite=False,
        is_active=True,
        config={},
        load_balance_strategy="none",
        created_at=now,
        updated_at=now,
        **_model_fields(model),
    )


def sync_official_public_configs(
    db: Session, models: list[ModelBase]
) -> OfficialConfigSync:
    """Ensure one public config per official model and drop per-tenant official copies."""

    models = [model for model in models if model is not None]
    if not models:
        return OfficialConfigSync([], [], 0)
    ids = {model.id for model in models}
    public_rows = [
        row
        for row in db.query(ModelConfig)
        .filter(
            ModelConfig.provider == _PROVIDER,
            ModelConfig.channel_id.is_(None),
            ModelConfig.is_public.is_(True),
        )
        .all()
        if _is_public_platform_row(row)
    ]
    sorted_rows = sorted(
        public_rows,
        key=lambda row: (str(getattr(row, "created_at", "") or ""), str(row.id)),
    )
    by_model_id = {
        row.model_id: row for row in sorted_rows if getattr(row, "model_id", None) in ids
    }
    alias_map: dict[str, list[ModelConfig]] = {}
    for row in sorted_rows:
        for alias in _config_aliases(row):
            alias_map.setdefault(alias, []).append(row)
    legacy_by_upstream: dict[str, ModelConfig] = {}
    for row in sorted_rows:
        if getattr(row, "model_id", None) is not None:
            continue
        ref = _upstream_ref(row)
        if ref and ref not in legacy_by_upstream:
            legacy_by_upstream[ref] = row

    created: list[ModelConfig] = []
    updated: list[ModelConfig] = []
    claimed: set[uuid.UUID] = set()
    matched: dict[uuid.UUID, ModelConfig] = {}
    sorted_models = sorted(models, key=lambda row: str(row.id))
    # Name/display match wins globally so a stale model_id/upstream link cannot
    # steal another model's public config row.
    for model in sorted_models:
        for alias in _model_aliases(model):
            match = next(
                (row for row in alias_map.get(alias, []) if row.id not in claimed),
                None,
            )
            if match is not None:
                matched[model.id] = match
                claimed.add(match.id)
                break
    for model in sorted_models:
        if model.id in matched:
            continue
        match = by_model_id.get(model.id)
        if match is not None and match.id not in claimed:
            matched[model.id] = match
            claimed.add(match.id)
            continue
        upstream = getattr(model, "upstream_catalog_id", None)
        if upstream is not None:
            match = legacy_by_upstream.get(str(upstream).lower())
            if match is not None and match.id not in claimed:
                matched[model.id] = match
                claimed.add(match.id)

    tenant_id: uuid.UUID | None = None
    for model in sorted_models:
        config = matched.get(model.id)
        if config is not None:
            changed = _apply_model_fields(config, model)
            if changed:
                updated.append(config)
            continue
        if tenant_id is None:
            tenant_id = _public_config_tenant_id(db)
        if tenant_id is None:
            continue
        config = _new_public_config(model, tenant_id)
        created.append(config)
        claimed.add(config.id)

    if created:
        db.add_all(created)
    db.flush()
    deleted = 0
    try:
        nested = db.begin_nested() if callable(getattr(db, "begin_nested", None)) else None
        if nested is not None:
            with nested:
                deleted = db.query(ModelConfig).filter(
                    ModelConfig.provider == _PROVIDER,
                    ModelConfig.channel_id.is_(None),
                    ModelConfig.is_public.is_(False),
                    ModelConfig.model_id.in_(list(ids)),
                ).delete(synchronize_session=False)
        else:
            deleted = db.query(ModelConfig).filter(
                ModelConfig.provider == _PROVIDER,
                ModelConfig.channel_id.is_(None),
                ModelConfig.is_public.is_(False),
                ModelConfig.model_id.in_(list(ids)),
            ).delete(synchronize_session=False)
    except IntegrityError:
        logger.warning(
            "Official model tenant config cleanup blocked by references; rows kept", exc_info=True
        )
        deleted = 0
    db.flush()
    return OfficialConfigSync(created, updated, deleted or 0)


__all__ = ["OfficialConfigSync", "sync_official_public_configs"]
