"""HTTP classifier for single-message emotion detection."""

from __future__ import annotations

import httpx
from redbear_model.emotion.client import (
    EmotionFallback,
    classify_emotion,
    predict_emotion,
)
from redbear_model.emotion.contracts import FastWriteEmotionResult

from src.config import ProfileSettings


class EmotionClassifier:
    def __init__(self, settings: ProfileSettings) -> None:
        self._settings = settings
        self._client: httpx.AsyncClient | None = None

    async def predict(
        self, message: str, *, fallback: EmotionFallback | None = None,
    ) -> FastWriteEmotionResult | None:
        settings = self._settings
        api_key = settings.emotion_api_key.get_secret_value()
        url = settings.emotion_url
        if not (url and api_key and settings.emotion_model):
            return None

        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=settings.emotion_http_timeout_seconds, trust_env=False
            )
        client = self._client

        async def predict(text: str) -> FastWriteEmotionResult:
            return await predict_emotion(client, url, api_key, settings.emotion_model, text)

        return await classify_emotion(
            predict, message, settings.emotion_total_timeout_seconds,
            fallback=fallback,
        )

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()
