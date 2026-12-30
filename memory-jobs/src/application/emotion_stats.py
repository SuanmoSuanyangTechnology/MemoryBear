"""Nightly scan and incremental sync of dialogue emotions."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from time import monotonic
from uuid import uuid4

from src.application.ports.emotion_stats import (
    DialogueEmotionSource,
    EmotionReservation,
    EmotionStatsRepository,
)
from src.application.ports.shared.publishing import UnitPublisher
from src.application.shared.background import BackgroundWorkResult, release_reservation
from src.domain.shared.clock import utc_now_naive

logger = logging.getLogger(__name__)
_BEIJING_OFFSET = timedelta(hours=8)
_DAY = timedelta(days=1)


class EmotionSyncFailed(Exception):
    """Only a failed data sync is retryable, after the token check."""


@dataclass(frozen=True)
class EmotionStats:
    repository: EmotionStatsRepository
    source: DialogueEmotionSource
    reservation: Callable[[], EmotionReservation | None]
    publisher: UnitPublisher

    def scan(self) -> BackgroundWorkResult:
        started = monotonic()
        lock = self.reservation()
        if lock is None:
            raise RuntimeError("Redis unavailable: emotion stats scan requires inflight locks")

        # Include delayed write_time updates from the day before yesterday.
        users = self.repository.active_user_ids(utc_now_naive() - timedelta(hours=49))
        dispatched = skipped = failed = 0
        for user_id in users:
            token = uuid4().hex
            try:
                acquired = lock.reserve(user_id, token)
            except Exception:
                logger.exception("Emotion stats reservation failed user=%s", user_id)
                failed += 1
                continue
            if not acquired:
                skipped += 1
                continue
            try:
                self.publisher.publish_emotion_stats(end_user_id=user_id, inflight_token=token)
                dispatched += 1
            except Exception:
                logger.exception("Emotion stats dispatch failed user=%s", user_id)
                release_reservation(lock, user_id, token)
                failed += 1

        report = {
            "dispatched": dispatched,
            "skip_inflight": skipped,
            "failed": failed,
            "total_candidates": len(users),
            "elapsed_time": monotonic() - started,
        }
        logger.info("Emotion stats scan completed %s", report)
        return BackgroundWorkResult("SUCCESS", report)

    def sync_for_user(
        self, end_user_id: str, inflight_token: str | None = None
    ) -> BackgroundWorkResult:
        started = monotonic()
        lock = self.reservation()
        if lock is not None and inflight_token and not lock.is_owner(end_user_id, inflight_token):
            return BackgroundWorkResult(
                "SKIPPED_STALE_INFLIGHT",
                {"end_user_id": end_user_id, "elapsed_time": monotonic() - started},
            )

        try:
            start, end = self._window(end_user_id)
            rows = self.source.dialogues(end_user_id, start, end)
            count = self.repository.upsert(end_user_id, rows)
        except Exception as exc:
            # Keep the same token through retries. On exhaustion let the 30 min TTL expire.
            raise EmotionSyncFailed(end_user_id) from exc

        if lock is not None and inflight_token:
            release_reservation(lock, end_user_id, inflight_token)
        logger.info(
            "Emotion stats synced user=%s window=[%s, %s) upserted=%s",
            end_user_id,
            start,
            end,
            count,
        )
        return BackgroundWorkResult(
            "SUCCESS",
            {
                "end_user_id": end_user_id,
                "total_dialogues": count,
                "elapsed_time": monotonic() - started,
            },
        )

    def _window(self, user_id: str) -> tuple[datetime, datetime]:
        # Beijing midnight expressed as naive UTC. Only PG coverage selects the window.
        today = (utc_now_naive() + _BEIJING_OFFSET).date()
        end = datetime.combine(today, time.min) - _BEIJING_OFFSET
        yesterday = end - _DAY
        previous = yesterday - _DAY
        covered = self.repository.has_dialogue(user_id, previous, yesterday)
        return (yesterday if covered else previous), end
