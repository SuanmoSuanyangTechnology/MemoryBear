"""First-layer entity deduplication (API parity).

Ported from ``api/app/core/memory/storage_services/extraction_engine/
deduplication/deduped_and_disamb.py``. Only the write-time first layer is
kept: special-entity normalisation, exact ``(end_user_id, name, entity_type)``
merge with attribute fusion, and edge endpoint redirection/deduplication.
Fuzzy / alias / LLM merges run later in the reflection stage.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from src.domain.shared.clock import to_iso_z, utc_now_naive
from src.domain.write.graph.models import (
    EntityEntityEdge,
    ExtractedEntityNode,
    StatementEntityEdge,
)
from src.domain.write.graph.ontology import get_type_id

logger = logging.getLogger(__name__)

_USER_PLACEHOLDER_NAMES = {"用户", "我", "user", "i"}
_ASSISTANT_PLACEHOLDER_NAMES = {
    "ai助手",
    "助手",
    "人工智能助手",
    "智能助手",
    "智能体",
    "ai assistant",
    "assistant",
}
_CANONICAL_USER_NAME = "用户"
_CANONICAL_USER_TYPE = "用户"
_CANONICAL_ASSISTANT_NAME = "AI助手"
_CANONICAL_ASSISTANT_TYPE = "Agent"
_ALL_USER_NAMES = _USER_PLACEHOLDER_NAMES
_ALL_ASSISTANT_NAMES = _ASSISTANT_PLACEHOLDER_NAMES


def _normalize_aliases(entity_name: str, aliases: list[str]) -> list[str]:
    seen: dict[str, str] = {}
    entity_name_lower = (entity_name or "").strip().lower()
    for alias in aliases:
        if not alias:
            continue
        stripped = str(alias).strip()
        if not stripped:
            continue
        lower = stripped.lower()
        if lower == entity_name_lower:
            continue
        if lower not in seen:
            seen[lower] = stripped
    return sorted(seen.values())


def _is_user_entity(entity: ExtractedEntityNode) -> bool:
    name = (getattr(entity, "name", "") or "").strip().lower()
    etype = (getattr(entity, "entity_type", "") or "").strip()
    return name in _ALL_USER_NAMES or etype == _CANONICAL_USER_TYPE


def _is_assistant_entity(entity: ExtractedEntityNode) -> bool:
    name = (getattr(entity, "name", "") or "").strip().lower()
    etype = (getattr(entity, "entity_type", "") or "").strip()
    return name in _ALL_ASSISTANT_NAMES or etype == _CANONICAL_ASSISTANT_TYPE


def _unify_entity_type(
    canonical: ExtractedEntityNode,
    losing: ExtractedEntityNode,
    suggested_type: str | None = None,
) -> None:
    canonical_type = (getattr(canonical, "entity_type", "") or "").strip()
    losing_type = (getattr(losing, "entity_type", "") or "").strip()
    new_type: str | None = None
    if suggested_type and suggested_type.strip():
        new_type = suggested_type.strip()
    elif canonical_type.upper() == "UNKNOWN" and losing_type.upper() != "UNKNOWN":
        new_type = losing_type
    elif canonical_type and losing_type and canonical_type != losing_type:
        generic_types = {
            "Concept",
            "Phenomenon",
            "Condition",
            "State",
            "Attribute",
            "Event",
        }
        canonical_is_generic = canonical_type in generic_types
        losing_is_generic = losing_type in generic_types
        if canonical_is_generic and not losing_is_generic:
            new_type = losing_type
        elif not canonical_is_generic and losing_is_generic:
            pass
        elif len(losing_type) > len(canonical_type):
            new_type = losing_type
    if new_type is not None:
        canonical.entity_type = new_type
        canonical.type_id = get_type_id(new_type)


def _merge_attribute(
    canonical: ExtractedEntityNode, ent: ExtractedEntityNode
) -> None:
    can_strength = (getattr(canonical, "connect_strength", "") or "").lower()
    inc_strength = (getattr(ent, "connect_strength", "") or "").lower()
    pair = {can_strength, inc_strength} - {""}
    if pair:
        if "both" in pair or pair == {"strong", "weak"}:
            canonical.connect_strength = "both"
        elif pair == {"strong"}:
            canonical.connect_strength = "strong"
        elif pair == {"weak"}:
            canonical.connect_strength = "weak"
        else:
            canonical.connect_strength = next(iter(pair))

    try:
        canonical_name = (getattr(canonical, "name", "") or "").strip()
        if canonical_name.lower() not in _USER_PLACEHOLDER_NAMES:
            incoming_name = (getattr(ent, "name", "") or "").strip()
            all_aliases = list(getattr(canonical, "aliases", []) or [])
            if (
                incoming_name
                and incoming_name != canonical_name
                and incoming_name.lower() not in _USER_PLACEHOLDER_NAMES
            ):
                all_aliases.append(incoming_name)
            all_aliases.extend(
                a
                for a in (getattr(ent, "aliases", []) or [])
                if a and a.strip().lower() not in _USER_PLACEHOLDER_NAMES
            )
            try:
                canonical.aliases = _normalize_aliases(canonical_name, all_aliases)
            except Exception:
                seen_normalized: set[str] = set()
                unique_aliases: list[str] = []
                for alias in all_aliases:
                    if not alias:
                        continue
                    stripped = str(alias).strip()
                    if not stripped or stripped == canonical_name:
                        continue
                    normalized = stripped.lower()
                    if normalized not in seen_normalized:
                        seen_normalized.add(normalized)
                        unique_aliases.append(stripped)
                canonical.aliases = sorted(unique_aliases)
    except Exception:  # noqa: BLE001
        pass

    try:
        desc_a = (getattr(canonical, "description", "") or "").strip()
        desc_b = (getattr(ent, "description", "") or "").strip()
        if desc_b and desc_b != desc_a:
            if desc_a:
                existing_parts = {
                    p.strip()
                    for p in desc_a.replace("；", ";").split(";")
                    if p.strip()
                }
                if desc_b not in existing_parts:
                    canonical.description = f"{desc_a}；{desc_b}"
            else:
                canonical.description = desc_b
    except Exception:  # noqa: BLE001
        pass

    try:
        if getattr(ent, "is_explicit_memory", False) and not getattr(
            canonical, "is_explicit_memory", False
        ):
            canonical.is_explicit_memory = True
    except Exception:  # noqa: BLE001
        pass

    try:
        emb_a = getattr(canonical, "name_embedding", []) or []
        emb_b = getattr(ent, "name_embedding", []) or []
        if not emb_a and emb_b:
            canonical.name_embedding = emb_b
    except Exception:  # noqa: BLE001
        pass

    try:
        if (
            getattr(ent, "created_at", None)
            and getattr(canonical, "created_at", None)
            and ent.created_at > canonical.created_at
        ):
            canonical.created_at = ent.created_at
    except Exception:  # noqa: BLE001
        pass

    try:
        canonical.extraction_count = getattr(canonical, "extraction_count", 1) + getattr(
            ent, "extraction_count", 1
        )
    except Exception:  # noqa: BLE001
        pass


def clean_cross_role_aliases(
    entity_nodes: list[ExtractedEntityNode],
    external_assistant_aliases: set[str] | None = None,
) -> None:
    assistant_aliases = set(external_assistant_aliases or set())
    user_aliases: set[str] = set()
    for ent in entity_nodes:
        if _is_assistant_entity(ent):
            for alias in getattr(ent, "aliases", []) or []:
                assistant_aliases.add(alias.strip().lower())
        elif _is_user_entity(ent):
            for alias in getattr(ent, "aliases", []) or []:
                user_aliases.add(alias.strip().lower())
    if assistant_aliases:
        for ent in entity_nodes:
            if _is_user_entity(ent):
                original = getattr(ent, "aliases", []) or []
                cleaned = [
                    a for a in original if a.strip().lower() not in assistant_aliases
                ]
                if len(cleaned) < len(original):
                    ent.aliases = cleaned
    if user_aliases:
        for ent in entity_nodes:
            if _is_assistant_entity(ent):
                original = getattr(ent, "aliases", []) or []
                cleaned = [
                    a for a in original if a.strip().lower() not in user_aliases
                ]
                if len(cleaned) < len(original):
                    ent.aliases = cleaned


def normalize_special_entity_names(entity_nodes: list[ExtractedEntityNode]) -> None:
    for ent in entity_nodes:
        name = (getattr(ent, "name", "") or "").strip()
        name_lower = name.lower()
        if name_lower in _USER_PLACEHOLDER_NAMES:
            ent.name = _CANONICAL_USER_NAME
            ent.entity_type = _CANONICAL_USER_TYPE
            ent.type_id = 1
        elif name_lower in _ASSISTANT_PLACEHOLDER_NAMES:
            ent.name = _CANONICAL_ASSISTANT_NAME
            ent.entity_type = _CANONICAL_ASSISTANT_TYPE
            ent.type_id = 1
    clean_cross_role_aliases(entity_nodes)


def accurate_match(
    entity_nodes: list[ExtractedEntityNode],
) -> tuple[list[ExtractedEntityNode], dict[str, str], dict[str, dict[str, Any]]]:
    exact_merge_map: dict[str, dict[str, Any]] = {}
    canonical_map: dict[str, ExtractedEntityNode] = {}
    id_redirect: dict[str, str] = {}
    for ent in entity_nodes:
        name_norm = (getattr(ent, "name", "") or "").strip()
        type_norm = (getattr(ent, "entity_type", "") or "").strip()
        key = f"{getattr(ent, 'end_user_id', None)}|{name_norm}|{type_norm}"
        if key not in canonical_map:
            canonical_map[key] = ent
            id_redirect[ent.id] = ent.id
            continue
        canonical = canonical_map[key]
        _merge_attribute(canonical, ent)
        id_redirect[ent.id] = canonical.id
        try:
            k = (
                f"{canonical.end_user_id}|{(canonical.name or '').strip()}|"
                f"{(canonical.entity_type or '').strip()}"
            )
            if k not in exact_merge_map:
                exact_merge_map[k] = {
                    "canonical_id": canonical.id,
                    "end_user_id": canonical.end_user_id,
                    "name": canonical.name,
                    "entity_type": canonical.entity_type,
                    "merged_ids": set(),
                }
            exact_merge_map[k]["merged_ids"].add(ent.id)
        except Exception:  # noqa: BLE001
            pass
    return list(canonical_map.values()), id_redirect, exact_merge_map


def deduplicate_entities_and_edges(
    entity_nodes: list[ExtractedEntityNode],
    statement_entity_edges: Sequence[StatementEntityEdge],
    entity_entity_edges: Sequence[EntityEntityEdge],
    *,
    report_stage: str = "第一层去重消歧",
    report_append: bool = False,
    report_stage_notes: list[str] | None = None,
    write_report: bool = True,
) -> tuple[
    list[ExtractedEntityNode],
    list[StatementEntityEdge],
    list[EntityEntityEdge],
]:
    normalize_special_entity_names(entity_nodes)
    deduped_entities, id_redirect, exact_merge_map = accurate_match(entity_nodes)

    stmt_ent_map: dict[str, StatementEntityEdge] = {}
    for edge in statement_entity_edges:
        edge.target = id_redirect.get(edge.target, edge.target)
        key = f"{edge.source}_{edge.target}"
        if key not in stmt_ent_map:
            stmt_ent_map[key] = edge
        else:
            existing = stmt_ent_map[key]
            old_strength = getattr(existing, "connect_strength", "")
            new_strength = getattr(edge, "connect_strength", "")
            if old_strength != "strong" and new_strength == "strong":
                stmt_ent_map[key] = edge

    ent_ent_map: dict[str, EntityEntityEdge] = {}
    for edge in entity_entity_edges:
        edge.source = id_redirect.get(edge.source, edge.source)
        edge.target = id_redirect.get(edge.target, edge.target)
        key = f"{edge.source}_{edge.target}"
        if key not in ent_ent_map:
            ent_ent_map[key] = edge

    if write_report:
        _write_dedup_fusion_report(
            exact_merge_map=exact_merge_map,
            fuzzy_merge_records=[],
            local_llm_records=[],
            disamb_records=[],
            stage_label=report_stage,
            append=report_append,
            stage_notes=report_stage_notes,
        )

    return deduped_entities, list(stmt_ent_map.values()), list(ent_ent_map.values())


def _write_dedup_fusion_report(
    exact_merge_map: dict[str, dict[str, Any]],
    fuzzy_merge_records: list[str],
    local_llm_records: list[str],
    disamb_records: list[str] | None = None,
    stage_label: str | None = None,
    append: bool = False,
    stage_notes: list[str] | None = None,
) -> None:
    """Write the API's ``dedup_entity_output.txt`` report (best effort)."""
    try:
        from src.bootstrap import get_settings

        settings = get_settings()
        settings.ensure_memory_output_dir()
        out_path = settings.get_memory_output_path("dedup_entity_output.txt")
        report_lines: list[str] = []
        if not append:
            report_lines.append(f"去重融合报告 - {to_iso_z(utc_now_naive())}")
            report_lines.append("")
        if stage_label:
            if append:
                report_lines.append("")
            report_lines.append(f"=== {stage_label} ===")
            report_lines.append("")
        if stage_notes:
            for note in stage_notes:
                try:
                    report_lines.append(str(note))
                except Exception:  # noqa: BLE001 - report must not fail the write
                    pass
            report_lines.append("")
        report_lines.append("精确匹配去重：")
        aggregated_exact_lines: list[str] = []
        try:
            for key, info in (exact_merge_map or {}).items():
                merged_ids = sorted(info.get("merged_ids", set()))
                if merged_ids:
                    aggregated_exact_lines.append(
                        f"[精确] 键 {key} 规范实体 {info.get('canonical_id')} "
                        f"名称 '{info.get('name')}' 类型 {info.get('entity_type')} "
                        f"<- 合并实体IDs {', '.join(merged_ids)}"
                    )
        except Exception:  # noqa: BLE001
            pass
        report_lines.extend(
            aggregated_exact_lines if aggregated_exact_lines else ["无合并项"]
        )
        report_lines.append("")
        report_lines.append("LLM 决策消歧：")
        try:
            disamb_block_only = [
                line
                for line in (disamb_records or [])
                if str(line).startswith("[DISAMB阻断]")
                or str(line).startswith("[DISAMB异常阻断]")
            ]
        except Exception:  # noqa: BLE001
            disamb_block_only = list(disamb_records or [])
        report_lines.extend(
            disamb_block_only if disamb_block_only else ["未执行或无阻断/合并项"]
        )
        report_lines.append("")
        report_lines.append("模糊匹配去重：")
        report_lines.extend(
            fuzzy_merge_records if fuzzy_merge_records else ["未执行或无合并项"]
        )
        report_lines.append("")
        report_lines.append("LLM 决策去重：")
        try:
            def _is_llm_dedup_record(entry: str) -> bool:
                try:
                    return "[LLM去重]" in str(entry)
                except Exception:  # noqa: BLE001
                    return False

            llm_dedup_only = [
                line
                for line in (local_llm_records or [])
                if _is_llm_dedup_record(str(line))
            ]
            try:
                llm_dedup_only.extend(
                    line
                    for line in (disamb_records or [])
                    if _is_llm_dedup_record(str(line))
                )
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            llm_dedup_only = []
        try:
            import re as _re

            def _strip_block_prefix(value: str) -> str:
                try:
                    return _re.sub(r"^\[LLM块\d+\]\s*", "", str(value))
                except Exception:  # noqa: BLE001
                    return str(value)

            stripped = [
                _strip_block_prefix(line) for line in (llm_dedup_only or [])
            ]
            seen: set[str] = set()
            deduped_ordered: list[str] = []
            for line in stripped:
                if line not in seen:
                    seen.add(line)
                    deduped_ordered.append(line)
            llm_dedup_only = deduped_ordered
        except Exception:  # noqa: BLE001
            pass
        report_lines.extend(
            llm_dedup_only if llm_dedup_only else ["未执行或无合并项"]
        )
        with open(out_path, ("a" if append else "w"), encoding="utf-8") as handle:
            handle.write("\n".join(report_lines) + "\n")
    except Exception:  # noqa: BLE001 - silent, like the API
        pass


__all__ = [
    "_write_dedup_fusion_report",
    "accurate_match",
    "clean_cross_role_aliases",
    "deduplicate_entities_and_edges",
    "normalize_special_entity_names",
]