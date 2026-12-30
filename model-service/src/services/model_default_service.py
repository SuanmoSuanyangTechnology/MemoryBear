"""Default six-slot catalog configuration and per-tenant resolution."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from ..errors import BizCode, BusinessException
from ..models.models_model import LLM_FAMILY_TYPES, ModelBase, ModelConfig, ModelProvider
from ..models.references.workspace_model import WorkspaceDefaultModelPreset
from ..utils.datetime_utils import to_timestamp_ms, utcnow_naive
from .model_catalog_service import _display_name, _metadata
from .model_profile_view import normalize_type

DEFAULT_PRESET_KEY = "default"
WORKSPACE_MODEL_SLOTS = ("llm", "embedding", "rerank", "vision", "audio", "video")
REQUIRED_SLOTS = WORKSPACE_MODEL_SLOTS
_MODALITY_BY_SLOT = {"vision": "image", "audio": "audio", "video": "video"}


def _get_preset(db: Session, *, lock: bool = False) -> WorkspaceDefaultModelPreset | None:
    query = db.query(WorkspaceDefaultModelPreset).filter(
        WorkspaceDefaultModelPreset.singleton_key == DEFAULT_PRESET_KEY
    )
    if lock:
        query = query.with_for_update()
    return query.first()


def _base_ids_from_preset(
    db: Session, preset: WorkspaceDefaultModelPreset
) -> dict[str, uuid.UUID | None]:
    result: dict[str, uuid.UUID | None] = {slot: None for slot in WORKSPACE_MODEL_SLOTS}
    config_ids = {
        getattr(preset, f"{slot}_model_config_id", None)
        for slot in WORKSPACE_MODEL_SLOTS
        if getattr(preset, f"{slot}_model_config_id", None)
    }
    if not config_ids:
        return result
    config_rows = (
        db.query(
            ModelConfig.id,
            ModelConfig.model_id,
            ModelConfig.provider,
            ModelConfig.config,
            ModelConfig.name,
            ModelConfig.display_name,
        )
        .filter(ModelConfig.id.in_(config_ids))
        .all()
    )
    config_to_base: dict[uuid.UUID, uuid.UUID | None] = {}
    has_speedbear = any(
        provider == ModelProvider.SPEEDBEAR.value
        for _, _, provider, _, _, _ in config_rows
    )
    by_alias: dict[str, uuid.UUID] = {}
    by_upstream: dict[str, uuid.UUID] = {}
    if has_speedbear:
        bases = (
            db.query(ModelBase)
            .filter(ModelBase.provider == ModelProvider.SPEEDBEAR.value)
            .all()
        )
        for base in bases:
            for alias in (getattr(base, "name", None), _display_name(base)):
                key = str(alias or "").strip().lower()
                if key:
                    by_alias.setdefault(key, base.id)
            upstream_id = getattr(base, "upstream_catalog_id", None)
            if upstream_id is not None:
                by_upstream.setdefault(str(upstream_id).lower(), base.id)
    for config_id, model_id, provider, config, name, display_name in config_rows:
        if provider != ModelProvider.SPEEDBEAR.value:
            config_to_base[config_id] = model_id
            continue
        base_id = None
        for value in (name, display_name):
            alias = str(value or "").strip().lower()
            if alias and alias in by_alias:
                base_id = by_alias[alias]
                break
        if base_id is None and model_id is not None:
            base_id = model_id
        if base_id is None and isinstance(config, dict):
            raw = config.get("upstream_model_id")
            if raw is not None:
                try:
                    upstream = str(uuid.UUID(str(raw))).lower()
                except (TypeError, ValueError, AttributeError):
                    upstream = None
                if upstream is not None:
                    base_id = by_upstream.get(upstream)
        config_to_base[config_id] = base_id
    for slot in WORKSPACE_MODEL_SLOTS:
        config_id = getattr(preset, f"{slot}_model_config_id", None)
        result[slot] = config_to_base.get(config_id) if config_id else None
    return result


def serialize_default_config(
    db: Session, preset: WorkspaceDefaultModelPreset | None
) -> dict[str, Any]:
    if preset is None:
        return {}
    base_ids = _base_ids_from_preset(db, preset)
    data: dict[str, Any] = {
        slot: str(base_ids[slot]) if base_ids.get(slot) else None for slot in WORKSPACE_MODEL_SLOTS
    }
    data["updated_at"] = to_timestamp_ms(getattr(preset, "updated_at", None))
    return data


def _slot_matches(slot: str, model: ModelBase) -> bool:
    model_type = normalize_type(getattr(model, "type", None))
    if slot == "llm":
        return model_type in LLM_FAMILY_TYPES
    if slot == "embedding":
        return model_type == "embedding"
    if slot == "rerank":
        return model_type == "rerank"
    modality = _MODALITY_BY_SLOT.get(slot)
    if modality is None:
        return False
    return model_type in LLM_FAMILY_TYPES and modality in {
        str(item).lower() for item in (getattr(model, "input_modalities", None) or [])
    }


def _unavailable_reason(model: ModelBase | None) -> str | None:
    if model is None:
        return "not_found"
    if not bool(getattr(model, "is_official", False)):
        return "not_official"
    if bool(getattr(model, "is_deprecated", False)):
        return "deprecated"
    if str(getattr(model, "listing_status", "not_listed")) != "listed":
        return "not_listed"
    lifecycle = _metadata(model).get("lifecycle")
    if isinstance(lifecycle, dict):
        if lifecycle.get("phase") == "retired" or lifecycle.get("is_callable") is False:
            return "unavailable"
    return None


def _validate_slots(
    base_ids: dict[str, uuid.UUID | None], models: dict[uuid.UUID, ModelBase]
) -> None:
    issues: list[str] = []
    for slot in WORKSPACE_MODEL_SLOTS:
        base_id = base_ids.get(slot)
        if base_id is None:
            continue
        model = models.get(base_id)
        reason = _unavailable_reason(model)
        if reason is not None:
            issues.append(f"{slot}: {reason}")
            continue
        if not _slot_matches(slot, model):
            issues.append(f"{slot}: capability_mismatch")
    if issues:
        raise BusinessException(
            "默认模型配置不可用: " + "; ".join(issues), BizCode.INVALID_PARAMETER
        )


def get_default_config(db: Session) -> dict[str, Any]:
    return serialize_default_config(db, _get_preset(db))


def _public_config_ids_by_model(
    db: Session, model_ids: set[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    if not model_ids:
        return {}
    rows = (
        db.query(ModelConfig.model_id, ModelConfig.id)
        .filter(
            ModelConfig.is_public.is_(True),
            ModelConfig.provider == ModelProvider.SPEEDBEAR.value,
            ModelConfig.channel_id.is_(None),
            ModelConfig.is_active.is_(True),
            ModelConfig.model_id.in_(model_ids),
        )
        .order_by(ModelConfig.created_at.asc(), ModelConfig.id.asc())
        .all()
    )
    result: dict[uuid.UUID, uuid.UUID] = {}
    for model_id, config_id in rows:
        result.setdefault(model_id, config_id)
    return result


def _official_public_configs_by_slot(db: Session) -> dict[str, list[ModelConfig]]:
    configs = (
        db.query(ModelConfig)
        .options(joinedload(ModelConfig.model_base))
        .filter(
            ModelConfig.is_public.is_(True),
            ModelConfig.provider == ModelProvider.SPEEDBEAR.value,
            ModelConfig.channel_id.is_(None),
            ModelConfig.model_id.is_not(None),
            ModelConfig.is_active.is_(True),
        )
        .order_by(ModelConfig.created_at.asc(), ModelConfig.id.asc())
        .all()
    )
    eligible: list[tuple[ModelConfig, ModelBase]] = []
    for config in configs:
        base = getattr(config, "model_base", None)
        if base is None or not bool(getattr(base, "is_official", False)):
            continue
        if (
            str(getattr(base, "listing_status", "not_listed")) != "listed"
            or bool(getattr(base, "is_deprecated", False))
            or getattr(base, "upstream_missing_at", None) is not None
        ):
            continue
        eligible.append((config, base))
    eligible.sort(
        key=lambda pair: (
            str(getattr(pair[1], "name", "")).lower(),
            str(getattr(pair[1], "id", "")),
        )
    )
    grouped: dict[str, list[ModelConfig]] = {slot: [] for slot in WORKSPACE_MODEL_SLOTS}
    for config, base in eligible:
        for slot in WORKSPACE_MODEL_SLOTS:
            if _slot_matches(slot, base):
                grouped[slot].append(config)
    return grouped


def _link_preset_configs(db: Session, preset: WorkspaceDefaultModelPreset) -> None:
    config_ids = {
        getattr(preset, f"{slot}_model_config_id", None)
        for slot in WORKSPACE_MODEL_SLOTS
        if getattr(preset, f"{slot}_model_config_id", None)
    }
    if not config_ids:
        return
    rows = db.query(ModelConfig).filter(ModelConfig.id.in_(config_ids)).all()
    if not any(
        str(getattr(row, "provider", "") or "").lower()
        == ModelProvider.SPEEDBEAR.value
        for row in rows
    ):
        return
    bases = (
        db.query(ModelBase)
        .filter(ModelBase.provider == ModelProvider.SPEEDBEAR.value)
        .all()
    )
    by_alias: dict[str, ModelBase] = {}
    for base in bases:
        for alias in (getattr(base, "name", None), _display_name(base)):
            key = str(alias or "").strip().lower()
            if key:
                by_alias.setdefault(key, base)
    occupied_by: dict[uuid.UUID, uuid.UUID] = {}
    for config_id, model_id in (
        db.query(ModelConfig.id, ModelConfig.model_id)
        .filter(
            ModelConfig.provider == ModelProvider.SPEEDBEAR.value,
            ModelConfig.channel_id.is_(None),
            ModelConfig.is_public.is_(True),
            ModelConfig.model_id.is_not(None),
        )
        .all()
    ):
        occupied_by.setdefault(model_id, config_id)
    now = utcnow_naive()
    changed = False
    for row in rows:
        if str(getattr(row, "provider", "") or "").lower() != ModelProvider.SPEEDBEAR.value:
            continue
        base = None
        for value in (getattr(row, "name", None), getattr(row, "display_name", None)):
            key = str(value or "").strip().lower()
            if key and key in by_alias:
                base = by_alias[key]
                break
        if base is None:
            continue
        current_model_id = getattr(row, "model_id", None)
        if current_model_id == base.id:
            payload = getattr(row, "config", None)
            if isinstance(payload, dict) and "upstream_model_id" in payload:
                row.config = {
                    key: value for key, value in payload.items() if key != "upstream_model_id"
                }
                if hasattr(row, "updated_at"):
                    row.updated_at = now
                changed = True
            continue
        owner = occupied_by.get(base.id)
        if owner is not None and owner != row.id:
            continue
        if current_model_id is not None and occupied_by.get(current_model_id) == row.id:
            occupied_by.pop(current_model_id, None)
        row.model_id = base.id
        occupied_by[base.id] = row.id
        payload = getattr(row, "config", None)
        if isinstance(payload, dict) and "upstream_model_id" in payload:
            row.config = {
                key: value for key, value in payload.items() if key != "upstream_model_id"
            }
        if hasattr(row, "updated_at"):
            row.updated_at = now
        changed = True
    if changed:
        db.flush()


def backfill_default_model_preset(db: Session) -> list[str]:
    """Link preset config rows to ModelBase and fill only missing slots."""

    grouped = _official_public_configs_by_slot(db)
    if not any(grouped.values()):
        return []
    now = utcnow_naive()
    preset = _get_preset(db, lock=True)
    created = False
    if preset is None:
        preset = WorkspaceDefaultModelPreset(
            id=uuid.uuid4(),
            singleton_key=DEFAULT_PRESET_KEY,
            created_at=now,
        )
        created = True
    else:
        _link_preset_configs(db, preset)
    filled: list[str] = []
    for slot in WORKSPACE_MODEL_SLOTS:
        if getattr(preset, f"{slot}_model_config_id", None) is not None:
            continue
        candidates = grouped.get(slot) or []
        if not candidates:
            continue
        setattr(preset, f"{slot}_model_config_id", candidates[0].id)
        filled.append(slot)
    if not filled:
        return []
    if created:
        db.add(preset)
    preset.updated_at = now
    db.commit()
    db.refresh(preset)
    return filled


def update_default_config(db: Session, *, values: dict[str, uuid.UUID]) -> dict[str, Any]:
    base_ids: dict[str, uuid.UUID | None] = {
        slot: values.get(slot) for slot in WORKSPACE_MODEL_SLOTS
    }
    missing_slots = [slot for slot in WORKSPACE_MODEL_SLOTS if base_ids.get(slot) is None]
    if missing_slots:
        raise BusinessException(
            f"默认模型配置缺少必填槽位: {missing_slots}", BizCode.INVALID_PARAMETER
        )
    requested_ids = {value for value in base_ids.values() if value is not None}
    rows = db.query(ModelBase).filter(ModelBase.id.in_(requested_ids)).all()
    model_map = {row.id: row for row in rows}
    _validate_slots(base_ids, model_map)
    public_config_ids = _public_config_ids_by_model(db, requested_ids)
    missing_public = sorted(
        slot for slot, base_id in base_ids.items() if base_id not in public_config_ids
    )
    if missing_public:
        raise BusinessException(
            f"默认模型缺少官方公共配置: {missing_public}", BizCode.INVALID_PARAMETER
        )
    now = utcnow_naive()
    preset = _get_preset(db, lock=True)
    if preset is None:
        preset = WorkspaceDefaultModelPreset(
            id=uuid.uuid4(),
            singleton_key=DEFAULT_PRESET_KEY,
            created_at=now,
        )
        db.add(preset)
    for slot, base_id in base_ids.items():
        setattr(preset, f"{slot}_model_config_id", public_config_ids[base_id])
    preset.updated_at = now
    db.commit()
    db.refresh(preset)
    return serialize_default_config(db, preset)


def _new_platform_config(model: ModelBase, *, tenant_id: uuid.UUID) -> ModelConfig:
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


def _validate_explicit_configs(
    selection: dict[str, uuid.UUID], configs: dict[uuid.UUID, ModelConfig]
) -> None:
    issues: list[str] = []
    for slot, config_id in selection.items():
        config = configs.get(config_id)
        if config is None:
            issues.append(f"{slot}: not_found")
            continue
        if not config.is_active:
            issues.append(f"{slot}: inactive")
            continue
        base = getattr(config, "model_base", None)
        if base is not None and bool(getattr(base, "is_deprecated", False)):
            issues.append(f"{slot}: deprecated")
            continue
        if not _slot_matches(slot, config):
            issues.append(f"{slot}: capability_mismatch")
    if issues:
        raise BusinessException(
            "显式模型选择不可用: " + "; ".join(issues), BizCode.INVALID_PARAMETER
        )


def resolve_default_models_for_tenant(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    selection: dict[str, uuid.UUID | None] | None = None,
) -> dict[str, str]:
    explicit_raw = dict(selection or {})
    unknown_slots = sorted(set(explicit_raw) - set(WORKSPACE_MODEL_SLOTS))
    if unknown_slots:
        raise BusinessException(f"未知的模型槽位: {unknown_slots}", BizCode.INVALID_PARAMETER)
    explicit = {slot: value for slot, value in explicit_raw.items() if value is not None}
    template_slots = [slot for slot in WORKSPACE_MODEL_SLOTS if slot not in explicit]

    template_base_ids: dict[str, uuid.UUID] = {}
    if template_slots:
        # Serialize template resolution so concurrent space creations cannot
        # create duplicate tenant configs before the partial unique index lands.
        preset = _get_preset(db, lock=True)
        if preset is None:
            raise BusinessException("默认模型配置未设置", BizCode.CONFIG_MISSING)
        all_base_ids = _base_ids_from_preset(db, preset)
        missing = [slot for slot in template_slots if all_base_ids.get(slot) is None]
        if missing:
            raise BusinessException(f"默认模型配置缺少槽位: {missing}", BizCode.CONFIG_MISSING)
        template_base_ids = {slot: all_base_ids[slot] for slot in template_slots}

    unique_base_ids = set(template_base_ids.values())
    base_map: dict[uuid.UUID, ModelBase] = {}
    if unique_base_ids:
        base_rows = db.query(ModelBase).filter(ModelBase.id.in_(unique_base_ids)).all()
        base_map = {row.id: row for row in base_rows}
        _validate_slots(template_base_ids, base_map)

    explicit_configs: dict[uuid.UUID, ModelConfig] = {}
    if explicit:
        explicit_rows = (
            db.query(ModelConfig)
            .options(joinedload(ModelConfig.model_base))
            .filter(
                or_(
                    ModelConfig.tenant_id == tenant_id,
                    ModelConfig.is_public.is_(True),
                ),
                ModelConfig.id.in_(set(explicit.values())),
            )
            .all()
        )
        explicit_configs = {row.id: row for row in explicit_rows}
        _validate_explicit_configs(explicit, explicit_configs)

    configs_by_base: dict[uuid.UUID, list[ModelConfig]] = {}
    if unique_base_ids:
        existing_configs = (
            db.query(ModelConfig)
            .options(joinedload(ModelConfig.model_base))
            .filter(
                ModelConfig.model_id.in_(unique_base_ids),
                ModelConfig.provider == ModelProvider.SPEEDBEAR.value,
                ModelConfig.channel_id.is_(None),
                or_(
                    ModelConfig.tenant_id == tenant_id,
                    ModelConfig.is_public.is_(True),
                ),
            )
            .order_by(
                ModelConfig.is_active.desc(),
                ModelConfig.created_at.asc(),
                ModelConfig.id.asc(),
            )
            .all()
        )
        for config in existing_configs:
            if config.model_id is not None:
                configs_by_base.setdefault(config.model_id, []).append(config)

    chosen_by_base: dict[uuid.UUID, ModelConfig] = {}
    inactive_slots: list[str] = []
    missing_slots: list[str] = []
    for slot, base_id in template_base_ids.items():
        rows_for_base = configs_by_base.get(base_id, [])
        if not rows_for_base:
            missing_slots.append(slot)
            continue
        active_rows = [row for row in rows_for_base if row.is_active]
        if not active_rows:
            inactive_slots.append(slot)
        else:
            # Public official configs are shared; prefer them over tenant copies.
            chosen = next(
                (row for row in active_rows if bool(getattr(row, "is_public", False))), None
            ) or active_rows[0]
            chosen_by_base[base_id] = chosen
    if inactive_slots:
        raise BusinessException(
            f"默认模型对应的租户配置已停用: {inactive_slots}", BizCode.STATE_CONFLICT
        )
    if missing_slots:
        # Resolution is read-only: missing tenant configs are created through an
        # explicit add flow, never as a side effect of resolving defaults.
        raise BusinessException(
            f"默认模型尚未添加到租户: {missing_slots}", BizCode.CONFIG_MISSING
        )

    result: dict[str, str] = {
        slot: str(explicit_configs[config_id].id) for slot, config_id in explicit.items()
    }
    for slot, base_id in template_base_ids.items():
        result[slot] = str(chosen_by_base[base_id].id)
    return result


__all__ = [
    "DEFAULT_PRESET_KEY",
    "backfill_default_model_preset",
    "get_default_config",
    "resolve_default_models_for_tenant",
    "serialize_default_config",
    "update_default_config",
]
