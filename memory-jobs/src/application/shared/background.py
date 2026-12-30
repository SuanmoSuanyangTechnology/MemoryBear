"""Common dispatch counters and token ownership for background work."""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from uuid import uuid4

from src.application.ports.shared.reservation import Reservation

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BackgroundDispatchReport:
    candidates: int
    dispatched: int
    skip_inflight: int
    failed: int


@dataclass(frozen=True, slots=True)
class BackgroundWorkResult:
    status: str
    details: dict[str, object]


def dispatch_users(
    candidates: Iterable[tuple[str, str | None]],
    reservation: Reservation,
    publish: Callable[[str, str | None, str, int], None],
) -> BackgroundDispatchReport:
    total = dispatched = skip_inflight = failed = 0
    for user_id, workspace_id in candidates:
        total += 1
        token = uuid4().hex
        if not reservation.reserve(user_id, token):
            skip_inflight += 1
            continue
        try:
            publish(user_id, workspace_id, token, dispatched)
        except Exception:
            failed += 1
            release_reservation(reservation, user_id, token)
            logger.exception("Background dispatch failed user=%s", user_id)
        else:
            dispatched += 1
    report = BackgroundDispatchReport(total, dispatched, skip_inflight, failed)
    logger.info("Background dispatch completed report=%s", report)
    return report


def release_reservation(reservation: Reservation, user_id: str, token: str) -> None:
    try:
        reservation.release(user_id, token)
    except Exception:
        logger.exception("Background reservation will expire user=%s", user_id)
