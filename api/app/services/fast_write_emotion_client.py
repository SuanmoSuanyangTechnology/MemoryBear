"""Emotion classifier HTTP client for the API and fast-write worker."""

from __future__ import annotations

import asyncio
import threading

import httpx
from redbear_model.emotion.contracts import FastWriteEmotionResult as FastWriteEmotionResult
from redbear_model.emotion.client import predict_emotion

from app.core.config import settings

# 每线程一个 client：连接池绑定在创建它的 loop 上，threads pool 下每线程独立 loop，
# 故用 thread-local 隔离，避免跨 loop 复用。
_local = threading.local()


def _get_client() -> httpx.AsyncClient:
    """取当前线程/loop 的 AsyncClient；不存在或 loop 被换过则重建。"""
    loop = asyncio.get_event_loop()
    client = getattr(_local, "client", None)
    if client is None or getattr(_local, "loop", None) is not loop:
        _local.client = httpx.AsyncClient(
            timeout=settings.FAST_WRITE_EMOTION_HTTP_TIMEOUT_SECONDS,
            # 每线程串行、一次一请求：池子稳态只需 1 条，留 1 条余量给瞬时重连。
            limits=httpx.Limits(max_keepalive_connections=1, max_connections=2),
        )
        _local.loop = loop
    return _local.client


async def predict(text: str) -> FastWriteEmotionResult:
    return await predict_emotion(
        _get_client(), settings.FAST_WRITE_EMOTION_URL, settings.FAST_WRITE_EMOTION_API_KEY,
        settings.FAST_WRITE_EMOTION_MODEL, text,
    )
