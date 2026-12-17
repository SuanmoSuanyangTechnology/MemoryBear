"""Counting rules for the eight workspace memory categories."""

import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

MEMORY_TYPE_ORDER = (
    "PERCEPTUAL_MEMORY",
    "WORKING_MEMORY",
    "SHORT_TERM_MEMORY",
    "EXPLICIT_MEMORY",
    "IMPLICIT_MEMORY",
    "EMOTIONAL_MEMORY",
    "EPISODIC_MEMORY",
    "FORGET_MEMORY",
)

LEGACY_FIELDS = (
    "core_facts",
    "traits",
    "relations",
    "goals",
    "interests",
    "beliefs_or_stances",
    "anchors",
    "events",
)


PROFILE_FIELDS = (
    "name",
    "age",
    "from",
    "residence",
    "education",
    "occupation",
    "family",
    "religion_or_politics",
    "health",
    "person",
    "group",
    "object",
    "pet",
)


def _entry(value: Any) -> list[str] | None:
    if not isinstance(value, str):
        return None
    parts = [part.strip() for part in value.split("|", 2)]
    if len(parts) == 2:
        parts.insert(1, "")
    return parts if len(parts) == 3 and parts[2] else None


def count_profile_cards(metadata: Any, scene_names: dict[str, str]) -> int:
    metadata = metadata if isinstance(metadata, dict) else {}
    keys = {("default", key) for key in LEGACY_FIELDS if metadata.get(key)}
    for field in ("identity_background", "relationships"):
        values = metadata.get(field)
        for value in values if isinstance(values, list) else []:
            entry = _entry(value)
            if entry and entry[0] in PROFILE_FIELDS:
                keys.add(("default", entry[0]))
    domains = metadata.get("domain_specific_info")
    for scene, values in domains.items() if isinstance(domains, dict) else []:
        if not isinstance(scene, str) or not scene.strip() or not isinstance(values, list):
            continue
        try:
            UUID(scene)
        except ValueError:
            name = scene
        else:
            name = scene_names.get(str(UUID(scene)))
            if not name:
                continue
        for value in values:
            entry = _entry(value)
            if entry and entry[0] and not entry[1]:
                keys.add(("domain", name, entry[0]))
    return len(keys)


def _valid_date(value: Any) -> bool:
    if value is None:
        return False
    raw = value.iso_format() if hasattr(value, "iso_format") else str(value)
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        (dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)).timestamp()
        return True
    except (TypeError, ValueError, OverflowError, OSError):
        return False


def count_timeline_records(row: dict[str, Any]) -> int:
    if row.get("user_entity_count", 0) > 1:
        raise ValueError("User entity is not unique")
    events = 0
    for item in (row.get("event_timeline") or "").split("；"):
        match = re.match(r"^\[([^|]*)\|([^\]]*)\]\s*(.*)", item.strip())
        if match:
            start, end, body = match.groups()
            date = next((v for v in (start.strip(), end.strip()) if v and v != "NULL"), None)
            parts = body.split("|")
            if len(parts) >= 4 and parts[0].strip() and _valid_date(date):
                events += 1
    summaries = set()
    for item in row.get("summaries") or []:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if text is not None and str(text).strip() and "MemorySummaryChunk" not in str(text):
            if _valid_date(item.get("created_at")):
                summaries.add(text)
    return events + len(summaries)
