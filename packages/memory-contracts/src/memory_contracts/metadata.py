"""Exact, ordered merging of three-part metadata entries, independent of storage."""

import re
from typing import Any

_FAMILY_MEMBERS = {"father", "mother", "partner", "child", "sibling", "relative"}
_OBJECT_SEPARATOR = re.compile("[:：]")
_FACT_SEPARATOR = re.compile("[;；]")


def _merge_entries(entries: list[Any], *, by_object: bool) -> list[str]:
    # A plain string key preserves an unparseable object's whole entry and position.
    # Dicts preserve both first-seen group order and first-seen fact order.
    groups: dict[tuple[str, str, str] | str, dict[str, None]] = {}
    for entry in entries:
        if not isinstance(entry, str):
            continue
        parts = [part.strip() for part in entry.split("|", 2)]
        if len(parts) == 2:
            parts.insert(1, "")  # Legacy "field | body" has no level-3 key.
        if len(parts) != 3 or not parts[2]:
            continue

        field, level3, body = parts
        target = ""
        if by_object or (field == "family" and level3 in _FAMILY_MEMBERS):
            match = _OBJECT_SEPARATOR.search(body)
            if match is None or not (target := body[: match.start()].strip()):
                groups.setdefault(entry, {})
                continue
            body = body[match.end() :]

        facts = [part.strip() for part in _FACT_SEPARATOR.split(body) if part.strip()]
        if not facts:
            groups.setdefault(entry, {})
            continue
        group = groups.setdefault((field, level3, target), {})
        for fact in facts:
            group[fact] = None

    result = []
    for key, values in groups.items():
        if isinstance(key, str):
            result.append(key)
            continue
        field, level3, target = key
        prefix = f"{field} | {level3} | " if level3 else f"{field} | | "
        result.append(prefix + (f"{target}:" if target else "") + ";".join(values))
    return result


def merge_metadata_entries(metadata: Any) -> dict[str, Any]:
    """Merge only the supplied metadata arrays without mutating the source.

    Each scene has its own groups. Callers handling extraction must restore
    inactive scenes only after this step. Reads can pass just their own fields.
    """
    if not isinstance(metadata, dict):
        return {}

    merged: dict[str, Any] = {}
    for field in ("identity_background", "relationships"):
        entries = metadata.get(field)
        if isinstance(entries, list):
            merged[field] = _merge_entries(entries, by_object=field == "relationships")

    domains = metadata.get("domain_specific_info")
    if isinstance(domains, dict):
        merged["domain_specific_info"] = {
            scene: _merge_entries(entries, by_object=True)
            for scene, entries in domains.items()
            if isinstance(entries, list)
        }
    return merged
