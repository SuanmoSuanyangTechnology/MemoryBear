"""Workspace model options (``/internal/v1/workspace-model-options``).

Owner-side port of the monolith's ``get_workspace_model_options`` catalog and
its preset-item renderer. The identity service assembles the public responses;
this module supplies the six-slot grouped catalog and renders preset ids into
option items.

Parity notes (source: ``core/api/app/services/workspace_service.py``):
- catalog rows: ``is_active`` and (own tenant or public speedbear), deprecated
  bases excluded, then rows with an empty channel candidate chain dropped;
- catalog cache: identical keys and TTL as the host so invalidation paths keep
  working across both processes;
- preset items: direct id load with no deprecation/channel filtering, exactly
  like ``_build_workspace_preset_response``.
"""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from collections.abc import Iterator
from typing import Any

from redbear_model import ChannelSnapshot, ModelProfile, NoAvailableChannelError
from redbear_model.contracts import requires_bound_routing
from redbear_model.knowledge import KNOWLEDGE_MODEL_FIELDS, matches_knowledge_model_field
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from ..config import current_settings
from ..infrastructure.redis_cache import (
    CACHE_MISS,
    get_json,
    get_workspace_model_public_version,
    set_json,
    workspace_model_options_key,
)
from ..models.models_model import (
    LLM_FAMILY_TYPES,
    ModelBase,
    ModelConfig,
    ModelProvider,
)
from ..repositories.model_repository import listed_or_unmanaged_filter
from .channel_registry import SOURCE, candidate_channels_batch_sync
from .model_profile_view import custom_outputs, profile_of

logger = logging.getLogger(__name__)

_MODALITY_SLOTS = ("vision", "audio", "video")
_SLOT_MODALITIES = {"vision": "image", "audio": "audio", "video": "video"}
WORKSPACE_MODEL_SLOTS = ("llm", "embedding", "rerank", *_MODALITY_SLOTS)
# 知识库转写使用 DashScope 异步接口的单数 input.file_url，其他 ASR 模型协议不同。
_KNOWLEDGE_ASR_MODEL_ALLOWLIST = frozenset({"qwen3-asr-flash-filetrans"})
_CACHE_TTL_SECONDS = 300


def _serialize_option(model: ModelConfig, profile: ModelProfile | None = None) -> dict[str, Any]:
    profile = profile or profile_of(model)
    custom = model.custom_channel_id is not None and not model.is_legacy_channel
    return {
        "id": str(model.id),
        "name": model.name,
        "display_name": getattr(model, "display_name", None),
        "provider": getattr(model.provider, "value", model.provider),
        "type": profile.type.value
        if custom
        else getattr(model.type, "value", model.type),
        # 契约 v2 三列承载能力，旧 capability 键已从载荷下线
        "input_modalities": [str(item) for item in profile.input_modalities],
        "output_modalities": (
            custom_outputs(model)
            if custom
            else [str(item) for item in profile.output_modalities]
        ),
        "features": [str(item) for item in profile.features],
        "logo": model.logo,
        "is_public": bool(model.is_public),
        "is_deprecated": bool(
            getattr(model, "model_base", None) is not None
            and getattr(model.model_base, "is_deprecated", False)
        ),
    }


def _accessible_models(db: Session, tenant_id: uuid.UUID) -> list[ModelConfig]:
    return (
        db.query(ModelConfig)
        .options(joinedload(ModelConfig.model_base))
        .filter(ModelConfig.is_active.is_(True))
        .filter(
            or_(
                ModelConfig.tenant_id == tenant_id,
                (
                    (ModelConfig.provider == ModelProvider.SPEEDBEAR.value)
                    & ModelConfig.is_public.is_(True)
                ),
            )
        )
        .filter(~ModelConfig.model_base.has(ModelBase.is_deprecated.is_(True)))
        .filter(listed_or_unmanaged_filter())
        .all()
    )


def _models_with_channel(
    db: Session, rows: list[ModelConfig], tenant_id: uuid.UUID
) -> Iterator[tuple[ModelConfig, ChannelSnapshot]]:
    chains = candidate_channels_batch_sync(db, rows, tenant_id)
    for row in rows:
        if chain := chains.get(row.id):
            yield row, chain[0]


def _slot_matches(slot: str, model: ModelConfig) -> bool:
    model_type = str(model.type)
    if slot == "llm":
        return model_type in LLM_FAMILY_TYPES
    if slot == "embedding":
        return model_type == "embedding"
    if slot == "rerank":
        return model_type == "rerank"
    modality = _SLOT_MODALITIES.get(slot)
    if modality is None:
        return False
    profile = profile_of(model)
    return model_type in LLM_FAMILY_TYPES and modality in {
        str(item).lower() for item in profile.input_modalities
    }


def _distinguish_connections(
    items: list[dict[str, Any]], connections: dict[str, ChannelSnapshot]
) -> None:
    labels = [item["display_name"] or item["name"] for item in items]
    counts = Counter(labels)
    duplicates = {}
    for index, label in enumerate(labels):
        channel = connections.get(items[index]["id"])
        if counts[label] > 1 and channel is not None:
            name = channel.extra.get("connection_name")
            if not isinstance(name, str) or not name:
                name = f"{channel.provider}-{str(channel.id)[:8]}"
            duplicates[index] = (label, name)
    pairs = Counter(duplicates.values())
    for index, (label, name) in duplicates.items():
        item = items[index]
        base = f"{label}（{name}）"
        if pairs[label, name] > 1 or base in counts:
            base = f"{label}（{name} · {item['id'][:8]}）"
        display = base
        while display in counts:
            counts[base] += 1
            display = f"{base} · {counts[base]}"
        counts[display] = 1
        # 同一配置可能同时出现在多个槽位，仅替换当前槽位的展示项。
        items[index] = {**item, "display_name": display}


def _group_options(models: list[ModelConfig]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {
        slot: [] for slot in WORKSPACE_MODEL_SLOTS
    }
    seen_ids: set[str] = set()

    for model in models:
        model_id = str(model.id)
        if model_id in seen_ids:
            continue
        seen_ids.add(model_id)
        data = _serialize_option(model)
        for slot in WORKSPACE_MODEL_SLOTS:
            if _slot_matches(slot, model):
                grouped[slot].append(data)

    return grouped


def get_knowledge_model_options(
    db: Session, *, tenant_id: uuid.UUID
) -> dict[str, list[dict[str, Any]]]:
    """按知识库用途实时筛选，避免复用空间音频聊天候选或过期的渠道缓存。"""
    grouped: dict[str, list[dict[str, Any]]] = {
        slot: [] for slot in KNOWLEDGE_MODEL_FIELDS.values()
    }
    # 渠道批查也会构造运行时快照，先剔除损坏记录，避免单行异常拖垮全部分组。
    candidates = []
    profiles = {}
    for model in _accessible_models(db, tenant_id):
        try:
            profile = SOURCE.config_snapshot(model).profile
        except NoAvailableChannelError:
            continue
        except ValueError:
            logger.warning("跳过能力配置无效的模型 model_id=%s", model.id)
            continue
        slots = [
            slot for field, slot in KNOWLEDGE_MODEL_FIELDS.items()
            if matches_knowledge_model_field(field, profile, model.provider)
            and (slot != "asr" or model.name in _KNOWLEDGE_ASR_MODEL_ALLOWLIST)
        ]
        if slots:
            candidates.append(model)
            profiles[model.id] = (profile, slots)
    for model, _ in _models_with_channel(db, candidates, tenant_id):
        profile, slots = profiles[model.id]
        option = _serialize_option(model, profile)
        for slot in slots:
            grouped[slot].append(option)
    return grouped


def get_workspace_model_options(
    db: Session, *, tenant_id: uuid.UUID
) -> dict[str, list[dict[str, Any]]]:
    """Six-slot catalog, cache-aside on the host's key and invalidation."""

    public_version = get_workspace_model_public_version()
    cache_key = workspace_model_options_key(tenant_id, public_version)
    cached = get_json(cache_key)
    if cached is not CACHE_MISS and isinstance(cached, dict):
        return cached

    rows = _accessible_models(db, tenant_id)
    community = current_settings().is_community_direct
    available, connections = [], {}
    for row, channel in _models_with_channel(db, rows, tenant_id):
        available.append(row)
        if community and row.custom_channel_id == channel.id and channel.source == "custom":
            connections[str(row.id)] = channel
    result = _group_options(available)
    if connections:
        for items in result.values():
            _distinguish_connections(items, connections)
    set_json(cache_key, result, _CACHE_TTL_SECONDS)
    return result


def _parse_model_ids(raw_ids: list[str]) -> list[uuid.UUID]:
    parsed: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for raw in raw_ids:
        try:
            model_id = uuid.UUID(str(raw))
        except (TypeError, ValueError):
            # Invalid ids are misses, never a 500.
            continue
        if model_id in seen:
            continue
        seen.add(model_id)
        parsed.append(model_id)
    return parsed


def _load_models_by_ids(
    db: Session, model_ids: list[uuid.UUID]
) -> list[ModelConfig]:
    return (
        db.query(ModelConfig)
        .options(joinedload(ModelConfig.model_base))
        .filter(ModelConfig.id.in_(model_ids))
        .all()
    )


def get_workspace_model_option_items(
    db: Session, *, tenant_id: uuid.UUID, raw_ids: list[str]
) -> list[dict[str, Any]]:
    """Render preset ids as option items; misses are silently dropped."""

    model_ids = _parse_model_ids(raw_ids)
    if not model_ids:
        return []
    model_map = {}
    for row in _load_models_by_ids(db, model_ids):
        if requires_bound_routing(str(row.provider), row.custom_channel_id, row.config):
            if row.tenant_id != tenant_id or row.custom_removed_at is not None or not row.type:
                continue
        model_map[row.id] = row
    items = [
        _serialize_option(model_map[model_id])
        for model_id in model_ids
        if model_id in model_map
    ]
    if len(items) != len(model_ids):
        logger.info(
            "workspace model option items: tenant=%s requested=%s hits=%s",
            tenant_id,
            len(model_ids),
            len(items),
        )
    return items


__all__ = [
    "WORKSPACE_MODEL_SLOTS",
    "get_workspace_model_option_items",
    "get_knowledge_model_options",
    "get_workspace_model_options",
]
