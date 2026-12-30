"""Merge a single profile field while retaining concurrent changes."""

# 领域规则：负责目标场景字段的新增、修改、删除、合并去重与并发变化保护，不执行外部 I/O。

from __future__ import annotations

import json
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any


def _entry_key(item: str) -> str:
    """归一化画像条目比较键，用于回填合并与去重。

    application/profile_cache/scene_names.py 中的 _entry_key 有相同逻辑。
    暂在各模块独立维护，避免改动现有功能；待复用场景充分后再统一抽取公共工具。
    """
    parts = [part.strip() for part in (item or "").strip().split("|", 2)]
    if len(parts) == 2:
        parts = [parts[0], "", parts[1]]
    return "|".join(parts)


def _fingerprint(key: str, value: str) -> str:
    return sha256(json.dumps([key, _entry_key(value)], ensure_ascii=False).encode()).hexdigest()


def _fingerprints(document: dict) -> set[str]:
    domains = document.get("domain_specific_info") or {}
    return {
        _fingerprint(key, value)
        for key, values in domains.items()
        if isinstance(values, list)
        for value in values
        if isinstance(value, str)
    }


def field_fact(value: object, field: str) -> bool:
    return isinstance(value, str) and "|" in value and value.split("|", 1)[0].strip() == field


def _entry_keys(domains: dict, key: str) -> set[str]:
    return {_entry_key(value) for value in (domains.get(key) or []) if isinstance(value, str)}


def _record(marker: str | None, updated: datetime | None, fingerprints: set[str]) -> dict:
    if not marker or updated is None:
        return {}
    candidate = json.loads(marker)
    matching = [
        version
        for version in (candidate, candidate.get("previous"))
        if version and version["origins"].keys() == fingerprints
    ]
    # Alias and display-name edits advance the row timestamp without
    # changing the facts. A rolled-back candidate must still match the row.
    for version in matching:
        if version["updated"] == updated.isoformat():
            return version
    return matching[0] if matching else {}


def profile_marker(
    marker: str | None, before: dict, previous: datetime | None, after: dict, updated: datetime
) -> str:
    """Track both surviving and withdrawn facts across writes and redeliveries."""
    retained = _fingerprints(before)
    record = _record(marker, previous, retained)
    origins = record.get("origins", {})
    current = _fingerprints(after)
    removed = record.get("removed", {}).copy()
    removed.update(dict.fromkeys(retained - current, updated.isoformat()))
    prior = previous.isoformat() if previous else updated.isoformat()
    # Backfill holds the profile row lock until commit. Keep the version
    # matching the locked row in case this candidate rolls back. Never chain
    # previous versions across writes.
    candidate = {
        "updated": updated.isoformat(),
        "removed": {key: time for key, time in removed.items() if key not in current},
        "origins": {
            fact: origins.get(fact, prior) if fact in retained else updated.isoformat()
            for fact in current
        },
    }
    if record:
        candidate["previous"] = {k: v for k, v in record.items() if k != "previous"}
    elif previous is not None:
        # The first tracked write can roll back before a name-only edit.
        candidate["previous"] = {
            "updated": prior,
            "origins": dict.fromkeys(retained, prior),
            "removed": {},
        }
    return json.dumps(candidate)


def merge_field(
    document: dict[str, Any],
    *,
    key: str,
    field_key: str,
    operation: str,
    facts: list[str],
    baseline: dict[str, list[str]],
    marker: str | None,
    updated_at: datetime | None,
    memory_cutoff: datetime,
) -> dict[str, Any]:
    """Only replace facts still present from the pre-extraction baseline."""
    original = document.get("domain_specific_info") or {}
    domains = original.copy()
    record = _record(marker, updated_at, _fingerprints(document))
    origins = record.get("origins", {})
    removed = record.get("removed", {})
    cutoff = memory_cutoff.astimezone(UTC).replace(tzinfo=None).isoformat()
    if facts:
        # Compare before pruning stale values. A concurrent correction may
        # also have removed a fact introduced by a previous delivery.
        withdrawn = _entry_keys(baseline, key) - _entry_keys(original, key)
        facts = [
            fact
            for fact in facts
            if _entry_key(fact) not in withdrawn
            and removed.get(_fingerprint(key, fact), "") < cutoff
        ]
    values = domains.get(key, [])
    if not isinstance(values, list):
        raise TypeError("Invalid stored scene profile")
    if operation == "remove":
        remaining = [value for value in values if not field_fact(value, field_key)]
    elif operation == "add":
        remaining = values.copy()
    else:
        # 修复旧事实残留：昵称等无关修改会推进整行 updated_at，但不代表目标字段已更新。
        # 有事实级 marker 时按其来源时间判断；无 marker 时以抽取前的目标字段基线为准，
        # 只替换基线中仍存在的旧事实，保留抽取期间新写入或修改的事实。
        stale = {
            _entry_key(value)
            for value in baseline.get(key, [])
            if field_fact(value, field_key)
            and (
                (origin := origins.get(_fingerprint(key, value))) is None
                or origin < cutoff
            )
        }
        remaining = [
            value for value in values if not (isinstance(value, str) and _entry_key(value) in stale)
        ]
    if facts:
        seen = {_entry_key(value) for value in remaining if isinstance(value, str)}
        for fact in facts:
            identity = _entry_key(fact)
            if identity not in seen:
                seen.add(identity)
                remaining.append(fact)
    if remaining:
        domains[key] = remaining
    elif operation != "add":
        domains.pop(key, None)
    if domains == original:
        return document
    return {**document, "domain_specific_info": domains}
