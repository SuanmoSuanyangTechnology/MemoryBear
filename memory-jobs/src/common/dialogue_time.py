"""Dialogue timestamp normalisation, matching the API's write pipeline.

``memory_messages.dialog_at`` is a business-side ISO string, not the row's
``created_at``. The API normalises it before persisting so downstream prompts can
anchor relative times. The fast-write path uses ``to_naive_utc`` for the
Dialogue's ``created_at`` and falls back to the server clock, exactly like the
API's ``ensure_dialog_at``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

logger = logging.getLogger(__name__)


def parse_iso_to_utc_naive(value: str | None) -> datetime | None:
    """Parse an ISO datetime and normalise to naive UTC (``None`` when empty).

    Raises ``ValueError`` for a non-empty malformed value. Callers that must keep
    a write alive on bad input use :func:`ensure_dialog_at` instead.
    """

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
        except (TypeError, ValueError) as exc:
            logger.debug(
                "Malformed dialog_at %r, falling back to the server clock: %s",
                value,
                exc,
            )
    fallback = now or datetime.now(UTC)
    if fallback.tzinfo is None:
        fallback = fallback.replace(tzinfo=UTC)
    return fallback.astimezone(UTC).isoformat()


def to_naive_utc(
    value: str | None, *, now: datetime | None = None
) -> datetime | None:
    """Business timestamp -> naive UTC datetime (the API's stored shape)."""

    if not (value and value.strip()) and now is None:
        return None
    normalised = ensure_dialog_at(value, now=now)
    return parse_iso_to_utc_naive(normalised)


__all__ = ["ensure_dialog_at", "parse_iso_to_utc_naive", "to_naive_utc"]
