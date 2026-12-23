"""Pure metadata migration policy shared by API reflection and memory-jobs."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence

METADATA_MIGRATION_CIRCUIT_BREAKER_KEY_FMT = (
    "metadata_migration:circuit_breaker:{workspace_id}"
)
LEGACY_INPUT_FIELDS = ("core_facts", "relations", "beliefs_or_stances", "anchors", "events")
#: Ignored legacy keys stay in ``KNOWN_METADATA_FIELDS`` so they are neither
#: migrated nor reported as unknown, and are never copied to ``meta_data_new``.
#: Unknown/non-whitelist fields are ignored by migration as well.
IGNORED_LEGACY_FIELDS = ("traits", "goals", "interests")
#: Compatibility surface: no legacy field blocks migration anymore.
UNSUPPORTED_LEGACY_FIELDS: tuple[str, ...] = ()
LEGACY_METADATA_FIELDS = (
    "core_facts",
    *IGNORED_LEGACY_FIELDS,
    "relations",
    "beliefs_or_stances",
    "anchors",
    "events",
)
NEW_FIELDS = ("identity_background", "relationships", "domain_specific_info")
KNOWN_METADATA_FIELDS = frozenset((*LEGACY_METADATA_FIELDS, *NEW_FIELDS))


def metadata_migration_circuit_breaker_key(workspace_id: str) -> str:
    """Return the shared Redis key used to pause a workspace after model failure."""

    return METADATA_MIGRATION_CIRCUIT_BREAKER_KEY_FMT.format(workspace_id=workspace_id)


def legacy_metadata_input(metadata: Mapping[str, object]) -> dict[str, object]:
    """Select only populated fields permitted in the migration prompt."""
    return {field: metadata[field] for field in LEGACY_INPUT_FIELDS if metadata.get(field)}


def apply_migration_response_operations(
    existing: object,
    operations: Sequence[Mapping[str, object]],
    response_entity_id: str,
    expected_entity_id: str,
) -> tuple[dict[str, object], int, int]:
    """Apply a parsed model response after checking its user identity."""
    if response_entity_id != expected_entity_id:
        raise ValueError("migration response does not contain the requested user")
    return apply_migration_operations(existing, operations)


def metadata_has_payload(metadata: object) -> bool:
    """Return whether metadata contains a known profile payload or any data.

    An empty object is the new-user baseline. Any non-empty object is retained in
    the legacy column until the migration task has atomically copied or converted
    it, so unknown historical keys are not silently bypassed by the write router.
    """
    if metadata is None:
        return False
    if not isinstance(metadata, Mapping):
        raise ValueError("metadata must be an object")
    return bool(metadata)


def metadata_has_legacy_input(metadata: object) -> bool:
    """Return whether the migration prompt has populated legacy fields."""
    return isinstance(metadata, Mapping) and bool(legacy_metadata_input(metadata))


def metadata_has_unsupported_legacy(metadata: object) -> bool:
    """Compatibility check retained for migration consumers.

    All fields outside the migratable legacy set are ignored instead of
    blocking migration, so this compatibility check never reports a blocker.
    """
    if metadata is None:
        return False
    if not isinstance(metadata, Mapping):
        raise ValueError("metadata must be an object")
    return any(metadata.get(field) for field in UNSUPPORTED_LEGACY_FIELDS)


def metadata_unknown_fields(metadata: object) -> tuple[str, ...]:
    """Return populated keys outside the known schema for diagnostics only."""
    if metadata is None:
        return ()
    if not isinstance(metadata, Mapping):
        raise ValueError("metadata must be an object")
    return tuple(
        str(key)
        for key, value in metadata.items()
        if key not in KNOWN_METADATA_FIELDS and value not in (None, "", [], {})
    )


def metadata_write_column(meta_data: object, meta_data_new: object) -> str:
    """Choose the write column from persisted state, never user creation time.

    A non-NULL new column is completed, while any non-empty legacy column is
    kept as the write baseline until the migration task succeeds. Empty legacy
    state can start directly in the new column.
    """
    if meta_data_new is not None:
        return "meta_data_new"
    return "meta_data" if metadata_has_payload(meta_data) else "meta_data_new"


def new_metadata(value: object) -> dict[str, object]:
    """Copy existing new keys, preserving domains without schema filtering."""
    if not isinstance(value, Mapping):
        raise ValueError("metadata must be an object")
    result = {key: copy.deepcopy(value[key]) for key in NEW_FIELDS if key in value}
    for key in NEW_FIELDS:
        expected = dict if key == "domain_specific_info" else list
        if key in result and not isinstance(result[key], expected):
            raise ValueError(f"invalid metadata field: {key}")
    return result


_IDENTITY_SLOTS = {
    "name": {"full_name", "preferred_alias"},
    "age": {"age_or_age_range", "date_of_birth"},
    "from": {"birthplace", "native_place"},
    "residence": {""},
    "education": {""},
    "occupation": {""},
    "family": {
        "living_status",
        "marital_status",
        "father",
        "mother",
        "partner",
        "child",
        "sibling",
        "relative",
    },
    "religion_or_politics": {"religion", "politics"},
    "health": {"physical", "mental"},
}


def _valid_entry(field: str, value: str) -> bool:
    parts = [part.strip() for part in value.split("|", 2)]
    if len(parts) != 3 or not parts[2]:
        return False
    category, slot, _ = parts
    if field == "identity_background":
        return slot in _IDENTITY_SLOTS.get(category, set())
    return category in {"person", "group", "object", "pet"} and not slot


def apply_migration_operations(
    existing: object,
    operations: Sequence[Mapping[str, object]],
) -> tuple[dict[str, object], int, int]:
    """Only add to the two basic keys. Never generate or prune domain data."""
    merged = new_metadata(existing)
    applied = rejected = valid = 0
    for operation in operations:
        field, value = operation.get("field"), operation.get("value")
        if (
            operation.get("op") != "add"
            or field not in ("identity_background", "relationships")
            or not isinstance(value, str)
            or not _valid_entry(field, value)
        ):
            rejected += 1
            continue
        valid += 1
        values = merged.setdefault(field, [])
        value = value.strip()
        if value in values:
            continue
        # Existing facts win for singleton slots; do not overwrite them with
        # a historical fact for which no reliable recency evidence exists.
        slot = tuple(part.strip() for part in value.split("|", 2)[:2])
        singleton = slot in {
            ("name", "full_name"),
            ("age", "date_of_birth"),
            ("age", "age_or_age_range"),
            ("from", "birthplace"),
            ("from", "native_place"),
            ("family", "marital_status"),
        }
        if singleton and any(
            isinstance(item, str) and tuple(part.strip() for part in item.split("|", 2)[:2]) == slot
            for item in values
        ):
            continue
        values.append(value)
        applied += 1
    if rejected and not valid:
        raise ValueError("migration output contains no valid applied operation")
    return merged, applied, rejected


def metadata_read_expression(meta_data, meta_data_new):
    """SQL NULL routing shared by all independent consumer repositories.

    SQLAlchemy stays an optional lazy import: transport-only SDK users do not
    need to install it. JSONB {} is deliberately not a fallback condition.
    """
    from sqlalchemy import case

    return case((meta_data_new.is_(None), meta_data), else_=meta_data_new).label("meta_data")
