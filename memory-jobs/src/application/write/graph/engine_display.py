"""Assemble the normal write's engine-display events (API parity).

Ported from ``MemoryEngineDisplayService.save_events`` and its builders. The
extraction/cross-modal/emotion events share a random operation id when
persisted; each final permanent Statement adds a MEMORY_VALUE /
PERMANENT_ADDED event with a stable operation id derived from the Statement id.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any
from uuid import NAMESPACE_DNS, uuid5

from src.application.ports.write.display import EngineDisplayEvent
from src.domain.shared.emotion_vocabulary import normalize_emotion_leaf

logger = logging.getLogger(__name__)

_ENGINE_EVENT_NAMESPACE = uuid5(NAMESPACE_DNS, "memory-bear.engine-display.events")

#: Generic role entities excluded from cross-modal topics.
_ROLE_ENTITY_NAMES = frozenset(
    {
        "用户",
        "我",
        "user",
        "i",
        "ai助手",
        "助手",
        "助理",
        "ai",
        "assistant",
        "ai回复",
        "ai assistant",
    }
)


def _build_extraction_event(command: Any) -> EngineDisplayEvent | None:
    statement_count = len(getattr(command, "statement_nodes", None) or [])
    entity_count = len(getattr(command, "entity_nodes", None) or [])
    relation_count = len(getattr(command, "entity_edges", None) or [])
    if statement_count == 0 and entity_count == 0 and relation_count == 0:
        return None
    return EngineDisplayEvent(
        engine_type="EXTRACTION",
        details={
            "statement_count": statement_count,
            "entity_count": entity_count,
            "relation_count": relation_count,
        },
    )


def _build_cross_modal_event(command: Any) -> EngineDisplayEvent | None:
    perceptual_edges = getattr(command, "perceptual_edges", None) or []
    perceptual_nodes = getattr(command, "perceptual_nodes", None) or []
    if not perceptual_edges:
        return None

    chunk_edges = [
        edge
        for edge in perceptual_edges
        if getattr(edge, "source_type", "") == "chunk"
    ]
    entity_edges = [
        edge
        for edge in perceptual_edges
        if getattr(edge, "source_type", "") == "entity"
    ]
    if not chunk_edges and not entity_edges:
        return None

    all_edge_targets = {edge.target for edge in chunk_edges + entity_edges}
    node_map = {node.id: node for node in perceptual_nodes}
    modality_counts: dict[str, int] = defaultdict(int)
    for target_id in all_edge_targets:
        node = node_map.get(target_id)
        if node is None:
            continue
        ptype = getattr(node, "perceptual_type", None)
        if ptype == 101:
            modality_counts["image"] += 1
        elif ptype == 102:
            modality_counts["video"] += 1
        elif ptype == 103:
            modality_counts["audio"] += 1
        elif ptype == 104:
            modality_counts["document"] += 1
        else:
            file_type = getattr(node, "file_type", "")
            if file_type:
                modality_counts[file_type] += 1

    topics: list[str] = []
    entity_nodes = getattr(command, "entity_nodes", None) or []
    if entity_edges and entity_nodes:
        entity_map = {entity.id: entity for entity in entity_nodes}
        topic_counter: dict[str, int] = defaultdict(int)
        for edge in entity_edges:
            entity = entity_map.get(edge.source)
            if entity and entity.name:
                name = entity.name.strip()
                if name.lower() not in _ROLE_ENTITY_NAMES:
                    topic_counter[name] += 1
        sorted_topics = sorted(topic_counter.items(), key=lambda item: (-item[1], item[0]))
        topics = [item[0] for item in sorted_topics]

    details: dict[str, Any] = {
        "modality_counts": dict(modality_counts),
        "chunk_association_count": len(chunk_edges),
        "entity_association_count": len(entity_edges),
    }
    if topics:
        details["topics"] = topics
    return EngineDisplayEvent(engine_type="CROSS_MODAL", details=details)


def _build_emotion_event(command: Any) -> EngineDisplayEvent | None:
    statement_nodes = getattr(command, "statement_nodes", None) or []
    user_statements = [
        node for node in statement_nodes if getattr(node, "speaker", None) == "user"
    ]
    emotion_stats: dict[str, dict[str, Any]] = {}
    for node in user_statements:
        etype_key = normalize_emotion_leaf(getattr(node, "emotion_type", None))
        if etype_key is None or etype_key == "neutral":
            continue
        if etype_key not in emotion_stats:
            emotion_stats[etype_key] = {"count": 0, "intensity_sum": 0.0}
        emotion_stats[etype_key]["count"] += 1
        intensity = getattr(node, "emotion_intensity", None)
        if intensity is not None:
            emotion_stats[etype_key]["intensity_sum"] += float(intensity)
    if not emotion_stats:
        return None
    return EngineDisplayEvent(
        engine_type="EMOTION",
        details={"emotion_stats": emotion_stats},
    )


def _build_permanent_added_events(command: Any) -> list[EngineDisplayEvent]:
    events: list[EngineDisplayEvent] = []
    for node in getattr(command, "statement_nodes", None) or []:
        if not bool(getattr(node, "is_permanent", False)):
            continue
        statement_id = getattr(node, "id", None)
        if not statement_id:
            continue
        events.append(
            EngineDisplayEvent(
                engine_type="MEMORY_VALUE",
                details={
                    "activity_type": "PERMANENT_ADDED",
                    "permanent_added_count": 1,
                },
                operation_id=uuid5(
                    _ENGINE_EVENT_NAMESPACE,
                    f"permanent-memory:{statement_id}",
                ),
            )
        )
    return events


def build_write_engine_display_events(command: Any) -> list[EngineDisplayEvent]:
    """Build the 0-3 base events plus one PERMANENT_ADDED per permanent Statement."""
    events: list[EngineDisplayEvent] = []
    try:
        for builder in (
            _build_extraction_event,
            _build_cross_modal_event,
            _build_emotion_event,
        ):
            event = builder(command)
            if event is not None:
                events.append(event)
    except Exception as exc:  # noqa: BLE001 - display is best effort
        logger.error("[EngineDisplay] 事件组装失败: error=%s", exc, exc_info=True)
        events = []
    try:
        events.extend(_build_permanent_added_events(command))
    except Exception as exc:  # noqa: BLE001 - only drop the permanent events
        logger.error(
            "[EngineDisplay] 永久记忆增量事件组装失败: error=%s", exc, exc_info=True
        )
    return events


__all__ = ["build_write_engine_display_events"]