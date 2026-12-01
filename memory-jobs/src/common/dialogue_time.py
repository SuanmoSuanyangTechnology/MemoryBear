"""Dialogue timestamp normalisation, matching the API's write pipeline.

``memory_messages.dialog_at`` is a business-side ISO string, not the row's
``created_at``. The API normalises it before persisting so downstream prompts can
anchor relative times, and it force-bumps a batch's dialog timestamps to be
strictly increasing. The A2 ingest slice writes the same table, so it must apply
the same rules; this module is the shared implementation and the parity tests
pin it against the API's behaviour.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

#: Same monotonic step the API uses inside one batch.
BATCH_DIALOG_STEP = timedelta(milliseconds=1)

#: The API's tolerant ISO pattern: 1-4 digit years, optional time and zone.
_HISTORICAL_DATETIME = re.compile(
    r"^(\d{1,4})-(\d{2})-(\d{2})"
    r"(?:T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(?:Z|([+-]\d{2}:\d{2}))?)?"
)


def parse_historical_datetime(value: object) -> datetime | None:
    """Parse a temporal string the way the API's graph models do.

    Supports historical years (e.g. ``0755-01-01``) and keeps the API's timezone
    rule: a ``Z``/offset suffix yields an aware datetime, everything else stays
    naive (Neo4j stores the two as different temporal types, so the exact object
    matters for parity).
    """

    if value is None:
        return None
    if hasattr(value, "to_native"):
        return value.to_native()  # type: ignore[no-any-return]
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    match = _HISTORICAL_DATETIME.match(value)
    if match:
        try:
            year = int(match.group(1))
            month = int(match.group(2))
            day = int(match.group(3))
            hour = int(match.group(4)) if match.group(4) else 0
            minute = int(match.group(5)) if match.group(5) else 0
            second = int(match.group(6)) if match.group(6) else 0
            microsecond = 0
            if match.group(7):
                microsecond = int(match.group(7).ljust(6, "0")[:6])
            tzinfo = UTC if ("Z" in value or match.group(8)) else None
            return datetime(
                year, month, day, hour, minute, second, microsecond, tzinfo=tzinfo
            )
        except (ValueError, OverflowError):
            return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001 - API parity: unparseable -> None
        return None


def to_iso_z(value: object) -> str | None:
    """Serialize a temporal value as an ISO-8601 UTC string with ``Z`` suffix."""

    parsed = parse_historical_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    else:
        parsed = parsed.astimezone(UTC)
    return parsed.isoformat().replace("+00:00", "Z")


def parse_iso_to_utc_naive(value: str | None) -> datetime | None:
    """Parse an ISO datetime and normalise to naive UTC (``None`` when empty)."""

    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


def ensure_dialog_at(value: str | None, *, now: datetime | None = None) -> str:
    """Return a valid UTC ISO string, falling back to the server clock.

    A non-empty but unparseable value falls back exactly like the API: the write
    must not fail because a caller sent a malformed timestamp.
    """

    if value and value.strip():
        try:
            parsed = parse_iso_to_utc_naive(value.strip())
            if parsed is not None:
                return parsed.replace(tzinfo=UTC).isoformat()
        except Exception:  # noqa: BLE001 - API parity: any parse failure falls back
            pass
    fallback = now or datetime.now(UTC)
    if fallback.tzinfo is None:
        fallback = fallback.replace(tzinfo=UTC)
    return fallback.astimezone(UTC).isoformat()


def to_naive_utc(
    value: str | None, *, now: datetime | None = None
) -> datetime | None:
    """Business timestamp -> naive UTC datetime (the API's stored shape)."""

    if not value and now is None:
        return None
    normalised = ensure_dialog_at(value, now=now)
    return parse_iso_to_utc_naive(normalised)


def normalise_batch_dialogs(
    values: list[str | None],
    *,
    now: datetime | None = None,
) -> list[str]:
    """Normalise dialog timestamps of one batch to be strictly increasing.

    The API compares parsed naive-UTC values and bumps a non-increasing entry by
    one millisecond, so a display query ordering only by time keeps the
    producer's order.
    """

    normalised: list[str] = []
    previous: datetime | None = None
    for value in values:
        dialog_at = ensure_dialog_at(value, now=now)
        parsed = parse_iso_to_utc_naive(dialog_at)
        if parsed is not None:
            if previous is not None and parsed <= previous:
                parsed = previous + BATCH_DIALOG_STEP
                dialog_at = parsed.replace(tzinfo=UTC).isoformat()
            previous = parsed
        normalised.append(dialog_at)
    return normalised


__all__ = [
    "BATCH_DIALOG_STEP",
    "ensure_dialog_at",
    "normalise_batch_dialogs",
    "parse_historical_datetime",
    "parse_iso_to_utc_naive",
    "to_iso_z",
    "to_naive_utc",
]