"""Model reference collection for configuration snapshots and draft
publication; mirrors the host ``model_impact_service`` helpers.

Reference surface = the default-model column plus ``model_id`` / ``reranker_id``
values anywhere in the configuration JSON (invalid UUID references are skipped).
"""

from __future__ import annotations

import uuid
from typing import Any

CONFIG_MODEL_REF_KEYS = frozenset({"model_id", "reranker_id"})


def iter_model_refs(config: Any, path: str = "") -> list[tuple[str, str]]:
    """Recursively collect ``(json path, raw value)`` for every model reference
    key in the configuration JSON.

    The path is what a caller needs to tell the user *where* the bad value sits
    (``nodes[3].config.metadata_model.model_id``); the reference surface matches
    :func:`config_model_refs` exactly.

    `model_id`: llm/agent/classifier/extractor top level + knowledge-base
    metadata_model nesting;
    `reranker_id`: knowledge-retrieval nodes and Agent knowledge-base tools
    (resolved to a key via rerank at runtime).
    """
    found: list[tuple[str, str]] = []
    if isinstance(config, dict):
        for key, value in config.items():
            child = f"{path}.{key}" if path else str(key)
            if key in CONFIG_MODEL_REF_KEYS and isinstance(value, str) and value:
                found.append((child, value))
            else:
                found.extend(iter_model_refs(value, child))
    elif isinstance(config, list):
        for index, item in enumerate(config):
            found.extend(iter_model_refs(item, f"{path}[{index}]"))
    return found


def config_model_refs(config: Any) -> set[str]:
    """Recursively collect model references from the configuration JSON
    (shared by published snapshots and draft publication)."""
    return {raw for _, raw in iter_model_refs(config)}


def invalid_config_refs(config: Any) -> list[tuple[str, str]]:
    """References whose value is not a UUID at all, with their JSON paths.

    ``config_ref_ids`` skips these silently, which let a snapshot carrying
    ``model_id: "not-a-uuid"`` reach publish unblocked and only fail at run
    time; callers that must reject it use this list.
    """
    invalid: list[tuple[str, str]] = []
    for path, raw in iter_model_refs(config):
        try:
            uuid.UUID(str(raw))
        except (TypeError, ValueError):
            invalid.append((path, raw))
    return invalid


def config_ref_ids(
    config: Any,
    default_model_config_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """Collect model reference ids for a snapshot (default-model column + JSON
    reference keys): de-duplicated, order-preserving; invalid UUIDs are skipped.

    Shared by publish, rollback, and workflow-publish-as-tool activation paths;
    same reference set as the impact scan.
    """
    ref_ids: list[uuid.UUID] = []
    if default_model_config_id is not None:
        ref_ids.append(default_model_config_id)
    for raw in config_model_refs(config):
        try:
            parsed = uuid.UUID(str(raw))
        except (TypeError, ValueError):
            continue
        if parsed not in ref_ids:
            ref_ids.append(parsed)
    return ref_ids


__all__ = [
    "CONFIG_MODEL_REF_KEYS",
    "config_model_refs",
    "config_ref_ids",
    "invalid_config_refs",
    "iter_model_refs",
]
