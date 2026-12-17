"""Fast-write BERT emotion branch (cache first, then HTTP).

Matches the API semantics:

* Redis key ``fastwrite:emotion:{message_id}`` is consumed with GETDEL (the fast
  path is its only reader); a hit skips BERT entirely.
* Only ``/v1/rerank`` top-1 is used; the emotion must be one of the ten buckets
  and the score must be in ``[0, 1]``.
* Any failure degrades to ``None`` -- a service outage must never look like
  ``neutral`` (the caller only writes emotion when a real result exists).
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from src.domain.shared.emotion_vocabulary import EMOTION_CODES as _DOMAIN_EMOTION_CODES

logger = logging.getLogger(__name__)

#: One source of truth with the domain normalizer; a new bucket must not be
#: accepted here and then dropped when the value is normalized.
EMOTION_CODES = frozenset(_DOMAIN_EMOTION_CODES)

CACHE_KEY_TEMPLATE = "fastwrite:emotion:{message_id}"


def build_cache_key(message_id: str) -> str:
    return CACHE_KEY_TEMPLATE.format(message_id=message_id)


@dataclass(frozen=True, slots=True)
class EmotionResult:
    emotion: str
    emotion_score: float


class FastWriteEmotionClassifier:
    """Resolve the emotion for one fast-write message."""

    def __init__(
        self,
        *,
        redis_provider: Callable[[], Any] | None = None,
        url: str = "",
        api_key: str = "",
        model: str = "",
        timeout_seconds: float = 5.0,
    ) -> None:
        self._redis_provider = redis_provider
        self._url = url
        self._api_key = api_key
        self._model = model
        self._timeout = timeout_seconds
        # One pooled client for the whole classifier: classify() is called from
        # the fast-write thread pool, and httpx.Client is thread-safe. A new
        # client per call would redo TCP/TLS setup on the hot path.
        self._client: httpx.Client | None = None
        self._client_lock = threading.Lock()

    def _http(self) -> httpx.Client:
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
        with self._client_lock:
            client, self._client = self._client, None
        if client is not None:
            client.close()

    def classify(self, text: str, message_id: str = "") -> EmotionResult | None:
        if not text:
            return None
        cached = self._take_cached(message_id)
        if cached is not None:
            logger.info("fast write emotion cache hit mid=%s", message_id)
            return cached
        if not (self._url and self._api_key and self._model):
            logger.warning("fast write emotion enabled but BERT is unconfigured")
            return None
        try:
            response = self._http().post(
                self._url,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json={"model": self._model, "query": text},
                timeout=self._timeout,
            )
            response.raise_for_status()
            return self._parse(response.json())
        except Exception as exc:  # noqa: BLE001 - degrade, never fail the write
            logger.warning(
                "fast write emotion failed, degrading to None: text_len=%s error=%s",
                len(text),
                exc,
            )
            return None

    def _take_cached(self, message_id: str) -> EmotionResult | None:
        if not message_id or self._redis_provider is None:
            return None
        try:
            client = self._redis_provider()
            key = build_cache_key(message_id)
            getdel = getattr(client, "getdel", None)
            raw = getdel(key) if getdel is not None else client.get(key)
            if raw is None:
                return None
            if getdel is None:
                client.delete(key)
            data = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
            # Validate cached values exactly like the HTTP path: a corrupted or
            # stale cache entry must not bypass the emotion/score checks.
            return self._parse(
                {
                    "top_emotion": data.get("emotion"),
                    "top_score": data.get("score"),
                }
            )
        except Exception as exc:  # noqa: BLE001 - a cache read must not fail a write
            logger.warning("fast write emotion cache read failed: %s", exc)
            return None

    @staticmethod
    def _parse(data: dict[str, Any]) -> EmotionResult | None:
        emotion = data.get("top_emotion")
        raw_score = data.get("top_score")
        if emotion not in EMOTION_CODES or raw_score is None:
            logger.warning(
                "fast write emotion payload invalid: emotion=%r score=%r",
                emotion,
                raw_score,
            )
            return None
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            logger.warning("fast write emotion score not numeric: %r", raw_score)
            return None
        if not 0.0 <= score <= 1.0:
            logger.warning("fast write emotion score out of range: %s", score)
            return None
        return EmotionResult(emotion=emotion, emotion_score=score)


__all__ = [
    "CACHE_KEY_TEMPLATE",
    "EMOTION_CODES",
    "EmotionResult",
    "FastWriteEmotionClassifier",
    "build_cache_key",
]
