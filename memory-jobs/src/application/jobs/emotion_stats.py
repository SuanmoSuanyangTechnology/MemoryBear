"""Inbound handlers for emotion statistics."""

from collections.abc import Mapping
from typing import Any

from src.application.emotion_stats import EmotionStats
from src.application.ports.jobs import JobSpec, ResourceClass
from src.application.shared.background import BackgroundWorkResult


class ScanEmotionStatsJob:
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=False)

    def __init__(self, stats: EmotionStats) -> None:
        self._stats = stats

    @staticmethod
    def bind_payload() -> dict[str, Any]:
        return {}

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> BackgroundWorkResult:
        return self._stats.scan()


class SyncEmotionStatsForUserJob:
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=False, retryable=True)

    def __init__(self, stats: EmotionStats) -> None:
        self._stats = stats

    @staticmethod
    def bind_payload(end_user_id: str, inflight_token: str | None = None) -> dict[str, Any]:
        return {"end_user_id": end_user_id, "inflight_token": inflight_token}

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> BackgroundWorkResult:
        return self._stats.sync_for_user(**payload)
