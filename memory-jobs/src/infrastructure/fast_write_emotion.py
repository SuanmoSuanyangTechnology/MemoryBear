"""Fast-write emotion classification (GPUStack, then the LLM fallback).

Parity with the API's ``FastWritePipeline._extract_emotion``:

* The reply path writes ``fastwrite:emotion:{version}:{model}:{message_id}`` and
  the fast path is its only reader, so a hit is consumed with GETDEL and skips
  classification. An unversioned legacy entry is never read.
* A miss classifies through GPUStack ``/predict`` into the shared hierarchical
  taxonomy (7 primaries / 30 leaves) and shares one total budget with the LLM
  fallback, exactly like ``redbear_model.emotion.client.classify_emotion``.
* Any failure degrades to ``None`` -- a service outage must never look like
  ``neutral`` (the caller only writes emotion when a real result exists).

The worker is synchronous and calls this from the fast-write thread pool, so
each classification runs its coroutine on a fresh event loop there. The HTTP
client is created per call: a pooled connection binds to the loop that opened
it, and ``asyncio.run`` closes that loop before returning.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
from redbear_model.emotion.client import (
    EmotionFallback,
    classify_emotion,
    emotion_cache_key,
    predict_emotion,
)
from redbear_model.emotion.contracts import FastWriteEmotionResult

logger = logging.getLogger(__name__)


def build_cache_key(model: str, message_id: str) -> str:
    """The key the reply path writes; versioned so old entries are not served."""
    return emotion_cache_key(model, message_id)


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
        total_timeout_seconds: float | None = None,
    ) -> None:
        self._redis_provider = redis_provider
        self._url = url
        self._api_key = api_key
        self._model = model
        # The HTTP client's own cap and the whole branch's budget are different
        # numbers in the API: ``FAST_WRITE_EMOTION_HTTP_TIMEOUT_SECONDS`` (5 s)
        # bounds one request, ``FAST_WRITE_EMOTION_TOTAL_TIMEOUT_SECONDS`` (3 s)
        # bounds GPUStack plus the fallback together.
        self._timeout = timeout_seconds
        self._total_timeout = (
            timeout_seconds if total_timeout_seconds is None else total_timeout_seconds
        )

    def classify(
        self,
        text: str,
        message_id: str = "",
        *,
        fallback: EmotionFallback | None = None,
    ) -> EmotionResult | None:
        if not text or not text.strip():
            return None
        cached = self._take_cached(message_id)
        if cached is not None:
            logger.info("fast write emotion cache hit mid=%s", message_id)
            return cached
        if not (self._url and self._api_key and self._model):
            logger.warning("fast write emotion enabled but the classifier is unconfigured")
            return None
        try:
            result = asyncio.run(self._classify(text, fallback))
        except RuntimeError as exc:
            # ``asyncio.run`` refuses to nest inside a running loop; the worker
            # never has one, so this is a wiring error rather than an outage.
            logger.warning("fast write emotion cannot run here: %s", exc)
            return None
        except Exception as exc:  # noqa: BLE001 - degrade, never fail the write
            logger.warning(
                "fast write emotion failed, degrading to None: text_len=%s error_type=%s",
                len(text),
                type(exc).__name__,
            )
            return None
        if result is None:
            logger.warning(
                "fast write emotion unclassified: mid=%s text_len=%s timeout=%ss",
                message_id,
                len(text),
                self._total_timeout,
            )
            return None
        return EmotionResult(emotion=result.emotion, emotion_score=result.score)

    async def _classify(
        self, text: str, fallback: EmotionFallback | None
    ) -> FastWriteEmotionResult | None:
        # Per-thread client: the pool binds to the loop that opened it, and this
        # loop ends with the call. One handshake per classified message is the
        # price of running the shared async classifier from a worker thread.
        async with httpx.AsyncClient(
            timeout=self._timeout,
            limits=httpx.Limits(max_keepalive_connections=1, max_connections=2),
            trust_env=False,
        ) as client:

            async def predict(message: str) -> FastWriteEmotionResult:
                return await predict_emotion(
                    client, self._url, self._api_key, self._model, message
                )

            return await classify_emotion(
                predict, text, self._total_timeout, fallback=fallback
            )

    def _take_cached(self, message_id: str) -> EmotionResult | None:
        if not message_id or self._redis_provider is None:
            return None
        try:
            client = self._redis_provider()
            key = build_cache_key(self._model, message_id)
            getdel = getattr(client, "getdel", None)
            raw = getdel(key) if getdel is not None else client.get(key)
            if raw is None:
                return None
            if getdel is None:
                client.delete(key)
            # The reply path stores ``FastWriteEmotionResult`` JSON; parsing it
            # through the shared model keeps a corrupted or stale entry from
            # bypassing the leaf/score checks.
            result = FastWriteEmotionResult.model_validate_json(raw)
        except Exception as exc:  # noqa: BLE001 - a cache read must not fail a write
            logger.warning("fast write emotion cache read failed: %s", exc)
            return None
        return EmotionResult(emotion=result.emotion, emotion_score=result.score)


__all__ = [
    "EmotionResult",
    "FastWriteEmotionClassifier",
    "build_cache_key",
]
