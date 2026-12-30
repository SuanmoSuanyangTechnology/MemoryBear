"""Emotion classifier HTTP client for Agent replies."""

from __future__ import annotations

import asyncio
import threading

import httpx
from redbear_model.emotion.contracts import FastWriteEmotionResult
from redbear_model.emotion.client import predict_emotion

from ..config import current_settings

# One client per thread: the connection pool is bound to the loop that created it, and under
# a thread pool each thread has its own loop, so thread-local isolation avoids cross-loop reuse.
_local = threading.local()


def _get_client() -> httpx.AsyncClient:
    """Get the AsyncClient for the current thread/loop; rebuild it if absent or if the loop changed."""
    loop = asyncio.get_event_loop()
    client = getattr(_local, "client", None)
    if client is None or getattr(_local, "loop", None) is not loop:
        _local.client = httpx.AsyncClient(
            timeout=current_settings().fast_write_emotion_http_timeout_seconds,
            # Serial per thread, one request at a time: the pool needs just 1 connection in
            # steady state, with 1 spare for transient reconnects.
            limits=httpx.Limits(max_keepalive_connections=1, max_connections=2),
        )
        _local.loop = loop
    return _local.client


async def predict(text: str) -> FastWriteEmotionResult:
    settings = current_settings()
    return await predict_emotion(
        _get_client(), settings.fast_write_emotion_url,
        settings.fast_write_emotion_api_key.get_secret_value(), settings.fast_write_emotion_model, text,
    )
