"""Update the API-owned profile through its existing metadata columns."""

import json
from datetime import UTC
from hashlib import sha256

from sqlalchemy import text
from task_bridge.metadata_migration import metadata_write_column


def _entry_key(item):
    """Comparison key: ``a|b|c`` and ``a | b | c`` are the same entry."""

    parts = [part.strip() for part in (item or "").strip().split("|", 2)]
    if len(parts) == 2:
        parts = [parts[0], "", parts[1]]
    return "|".join(parts)


def _fingerprint(key, value):
    return sha256(json.dumps([key, _entry_key(value)], ensure_ascii=False).encode()).hexdigest()


def _fingerprints(document):
    domains = document.get("domain_specific_info") or {}
    return {
        _fingerprint(key, value)
        for key, values in domains.items() if isinstance(values, list)
        for value in values if isinstance(value, str)
    }

_PROFILE = """
    SELECT i.meta_data, i.meta_data_new, u.created_at, i.updated_at
    FROM end_users u
    JOIN workspaces w ON w.id = u.workspace_id AND w.is_active IS TRUE
    JOIN end_user_info i ON i.end_user_id = u.id
    WHERE u.id = :user AND u.workspace_id = :workspace AND w.tenant_id = :tenant
      AND u.is_active IS TRUE
"""


def _scope(task, user):
    return {"user": user, "workspace": task.workspace_id, "tenant": task.tenant_id}


def _profile(row):
    column = metadata_write_column(row.created_at, row.meta_data_new)
    value = getattr(row, column)
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise TypeError("Invalid stored profile")
    domains = value.get("domain_specific_info")
    if domains is None:
        domains = {}
    if not isinstance(domains, dict):
        raise TypeError("Invalid stored profile domains")
    return column, value, domains


def _field_fact(value, field):
    return isinstance(value, str) and "|" in value and value.split("|", 1)[0].strip() == field


def _entry_keys(domains, key):
    return {_entry_key(value) for value in (domains.get(key) or []) if isinstance(value, str)}


def _record(marker, updated, fingerprints):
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


def profile_marker(marker, before, previous, after, updated):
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


def read_backfill_baseline(session, task, user):
    row = (session.execute(text(_PROFILE), _scope(task, user))).one_or_none()
    if row is None:
        return {}
    _, _, domains = _profile(row)
    # A name may have belonged to another scene before a rename. Only
    # migrated UUID keys prove ownership, even if the name is unique today.
    key = str(task.scene_type_id)
    values = domains.get(key)
    if not isinstance(values, list):
        return {}
    return {key: [value for value in values if _field_fact(value, task.field_key)]}


def apply_backfill(session, task, user, operation, facts, baseline, *, state):
    params = _scope(task, user)
    if facts:
        session.execute(
            text("""
            INSERT INTO end_user_info (id, end_user_id, other_name, created_at, updated_at)
            SELECT gen_random_uuid(), u.id, coalesce(u.other_name, ''), now(), now()
            FROM end_users u
            JOIN workspaces w ON w.id = u.workspace_id AND w.is_active IS TRUE
            WHERE u.id = :user AND u.workspace_id = :workspace AND w.tenant_id = :tenant
              AND u.is_active IS TRUE
            ON CONFLICT (end_user_id) DO NOTHING
        """),
            params,
        )
    row = (session.execute(text(_PROFILE + " FOR UPDATE OF i"), params)).one_or_none()
    if row is None:
        return
    column, document, original = _profile(row)
    domains = original.copy()
    key = str(task.scene_type_id)
    # Under the row lock a missing/expired marker or a rolled-back write
    # cannot authorize deleting facts from a newer, unrecognized document.
    redis = state.client()
    scope = f"{state.prefix}{task.tenant_id}:{task.workspace_id}"
    marker = redis.hget(scope + ":profiles", str(user))
    record = _record(marker, row.updated_at, _fingerprints(document))
    origins = record.get("origins", {})
    removed = record.get("removed", {})
    cutoff = task.memory_cutoff.astimezone(UTC).replace(tzinfo=None).isoformat()
    previous = row.updated_at.isoformat() if row.updated_at else cutoff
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
        remaining = [value for value in values if not _field_fact(value, task.field_key)]
    elif operation == "add":
        remaining = values.copy()
    else:
        # 已知缺陷（后续优化）：name/alias 编辑会推进 updated_at 且不登记改名前的 origins；
        # 缺少 marker 时 origins 回退到更新后的行时间，可能使旧事实不在 stale 集合内而无法替换。
        # 反思用旧字段标准提取的内容如何与回填数据对比也尚无方案，详见
        # docs/v0.5.10/本体字段回填-已知缺陷与后续优化.md。
        stale = {
            _entry_key(value)
            for value in baseline.get(key, [])
            if _field_fact(value, task.field_key)
            and origins.get(_fingerprint(key, value), previous) < cutoff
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
    if domains != original:
        merged = {**document, "domain_specific_info": domains}
        updated = session.scalar(
            text(f"""
            UPDATE end_user_info SET {column} = CAST(:document AS jsonb),
                updated_at = clock_timestamp() AT TIME ZONE 'UTC'
            WHERE end_user_id = :user RETURNING updated_at
        """),
            {"document": json.dumps(merged, ensure_ascii=False), "user": user},
        )

        # The PG row lock serializes this user's writes. Watch membership so
        # completing the last round cannot leave an orphaned profile hash.
        def store_marker(pipe):
            if pipe.exists(scope + ":active"):
                pipe.multi()
                pipe.hset(
                    scope + ":profiles",
                    str(user),
                    profile_marker(
                        marker,
                        document,
                        row.updated_at,
                        merged,
                        updated,
                    ),
                )

        redis.transaction(store_marker, scope + ":active")
