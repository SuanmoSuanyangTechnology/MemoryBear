"""Scene-continuity BERT client (sync HTTP)."""

from __future__ import annotations

import logging
import math
import threading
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
        # predict runs in the fast-write thread pool; one pooled client avoids
        # a new TCP/TLS connection for every message.
        self._client: httpx.Client | None = None
        self._client_lock = threading.Lock()

    def _http(self) -> httpx.Client:
        client = self._client
        if client is not None:
            return client
        with self._client_lock:
            if self._client is None:
                self._client = httpx.Client(
                    timeout=self._timeout,
                    limits=httpx.Limits(
                        max_keepalive_connections=2, max_connections=4
                    ),
                    trust_env=False,
                )
            return self._client

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            client.close()

    def predict(self, history_user_messages: Sequence[str], current: str) -> float:
        if not self._url or not self._model:
            raise SceneContinuityError("scene continuity is not configured")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        try:
            response = self._http().post(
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
