"""Scene-continuity BERT client (sync HTTP)."""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence

import httpx

logger = logging.getLogger(__name__)


class SceneContinuityError(RuntimeError):
    pass


class SceneContinuityBertClient:
    def __init__(
        self,
        *,
        url: str = "",
        model: str = "",
        api_key: str = "",
        timeout_seconds: float = 5.0,
    ) -> None:
        self._url = url
        self._model = model
        self._api_key = api_key
        self._timeout = timeout_seconds

    def predict(self, history_user_messages: Sequence[str], current: str) -> float:
        if not self._url or not self._model:
            raise SceneContinuityError("scene continuity is not configured")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        try:
            response = httpx.post(
                self._url,
                headers=headers,
                json={
                    "model": self._model,
                    "query": current,
                    "documents": list(history_user_messages),
                },
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise SceneContinuityError(str(exc)) from exc
        if not 200 <= response.status_code < 300:
            raise SceneContinuityError(f"HTTP {response.status_code}")
        try:
            data = response.json()
        except Exception as exc:
            raise SceneContinuityError("response is not JSON") from exc
        score = data.get("score") if isinstance(data, dict) else None
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            raise SceneContinuityError("score missing")
        value = float(score)
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise SceneContinuityError("score out of range")
        return value


__all__ = ["SceneContinuityBertClient", "SceneContinuityError"]
