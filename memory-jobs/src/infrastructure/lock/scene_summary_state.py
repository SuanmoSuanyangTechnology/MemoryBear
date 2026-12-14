"""Original token lock and cursor, sharing the API's result-backend Redis database."""

import json
import logging
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from task_bridge.redis_fair_lock import UNLOCK_SCRIPT

from src.application.ports.scene_summary import SceneSummaryScanState, SceneSummaryScanStateProvider
from src.domain.shared.clock import as_utc_aware, to_iso_z
from src.infrastructure.redis import RedisManager

logger = logging.getLogger(__name__)
_LOCK = "scene_summary:idle_scan_lock:v1"
_CURSOR = "scene_summary:idle_scan_cursor:v1"


class RedisSceneSummaryScanState(SceneSummaryScanState):
    def __init__(self, redis: RedisManager):
        self._redis = redis
        self._client = None
        self._token = uuid4().hex
        self._acquired = False

    def acquire(self) -> bool:
        try:
            self._client = self._redis.client()
            self._acquired = bool(self._client.set(_LOCK, self._token, nx=True, ex=300))
            return self._acquired
        except Exception:
            logger.warning(
                "[SceneSummary] Redis unavailable; bounded PG scan from beginning", exc_info=True
            )
            self._client = None
            return True

    def cursor(self):
        if self._client is not None:
            try:
                raw = self._client.get(_CURSOR)
                if raw:
                    value = json.loads(raw)
                    created = value.get("created_at")
                    parsed = (
                        datetime.fromisoformat(created.replace("Z", "+00:00")) if created else None
                    )
                    return (
                        as_utc_aware(parsed).replace(tzinfo=None) if parsed else None,
                        str(UUID(value["id"])),
                    )
            except Exception:
                logger.warning(
                    "[SceneSummary] Redis cursor unavailable; bounded PG fallback", exc_info=True
                )
                self.release()
                self._client = None
        return None, None

    def advance(self, result: dict[str, Any]) -> None:
        if self._client is None:
            return
        try:
            cursor = result["next_cursor"]
            if result["exhausted"] or cursor is None:
                self._client.delete(_CURSOR)
            else:
                self._client.set(
                    _CURSOR,
                    json.dumps(
                        {
                            "created_at": to_iso_z(cursor["created_at"]),
                            "id": cursor["id"],
                        }
                    ),
                    ex=86400 * 30,
                )
        except Exception:
            logger.warning("[SceneSummary] idle cursor update failed", exc_info=True)

    def release(self) -> None:
        if self._client is not None and self._acquired:
            try:
                self._client.eval(UNLOCK_SCRIPT, 1, _LOCK, self._token)
            except Exception:
                logger.warning("[SceneSummary] idle lock release failed", exc_info=True)
            self._acquired = False


class RedisSceneSummaryScanStateProvider(SceneSummaryScanStateProvider):
    def __init__(self, redis: RedisManager):
        self._redis = redis

    def open(self) -> SceneSummaryScanState:
        return RedisSceneSummaryScanState(self._redis)
