"""HTTP client for the normal-write extract-pruning model (API parity).

Ported from ``api/app/services/extract_pruning_client.py`` to a blocking
client: one POST per call, strict validation, no retries (the caller falls
back to the LLM prompt on any error).
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict

from src.config import JobsSettings

logger = logging.getLogger(__name__)

ASSISTANT_TYPES = frozenset(
    {
        "comfort",
        "suggestion",
        "recommendation",
        "warning",
        "instruction",
        "question",
        "agreement",
        "repetition",
        "other",
    }
)


class ExtractPruningResult(BaseModel):
    """Five required, strictly typed fields."""

    model_config = ConfigDict(strict=True, extra="forbid")

    assistant_memory_hint: str | None
    assistant_memory_type: str | None
    should_process_user_msg: bool | None
    processed_user_msg: str | None
    processed_user_topic_entity_hint: str | None


def validate_result(data: object, user_text: str, assistant_text: str) -> ExtractPruningResult:
    result = ExtractPruningResult.model_validate(data)

    def generated(value: str | None) -> bool:
        return value is not None and bool(value.strip()) and value.strip().lower() != "null"

    if assistant_text.strip():
        if not generated(result.assistant_memory_hint) or (
            result.assistant_memory_type not in ASSISTANT_TYPES
        ):
            raise ValueError("invalid assistant result")
    elif (
        result.assistant_memory_hint is not None
        or result.assistant_memory_type is not None
    ):
        raise ValueError("empty assistant must have null fields")

    user_fields = (result.processed_user_msg, result.processed_user_topic_entity_hint)
    if not user_text.strip():
        if result.should_process_user_msg is not None or any(
            value is not None for value in user_fields
        ):
            raise ValueError("empty user must have null fields")
    elif result.should_process_user_msg is True:
        if not all(generated(value) for value in user_fields):
            raise ValueError("processed user requires text and topic")
    elif result.should_process_user_msg is False:
        if any(value is not None for value in user_fields):
            raise ValueError("unprocessed user must have null generated fields")
    else:
        raise ValueError("nonempty user requires boolean gate")
    return result


class ExtractPruningClient:
    def __init__(self, settings: JobsSettings) -> None:
        self._settings = settings

    def is_available(self) -> bool:
        s = self._settings
        return bool(
            s.extract_pruning_enabled
            and s.extract_pruning_url.strip()
            and s.extract_pruning_api_key.strip()
            and s.extract_pruning_model.strip()
        )

    def predict(self, user_text: str, assistant_text: str) -> ExtractPruningResult:
        if not self.is_available():
            raise ValueError("extract-pruning is disabled or unconfigured")
        if not user_text.strip() and not assistant_text.strip():
            return validate_result(
                {name: None for name in ExtractPruningResult.model_fields}, "", ""
            )

        started = time.monotonic()
        s = self._settings
        try:
            timeout = s.extract_pruning_request_timeout_seconds
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError("request timeout must be finite and positive")
            with httpx.Client(timeout=timeout, trust_env=False) as client:
                response = client.post(
                    s.extract_pruning_url,
                    headers={
                        "Authorization": f"Bearer {s.extract_pruning_api_key}",
                        "X-GPUStack-Model": s.extract_pruning_model,
                    },
                    json={
                        "msgs": [
                            {"role": "User", "msg": user_text},
                            {"role": "Assistant", "msg": assistant_text},
                        ]
                    },
                )
                response.raise_for_status()
                result = validate_result(
                    response.json(), user_text, assistant_text
                )
        finally:
            logger.info("[ExtractPruning] elapsed=%.3fs", time.monotonic() - started)
        return result


def payload_dict(result: ExtractPruningResult) -> dict[str, Any]:
    return result.model_dump()


__all__ = [
    "ASSISTANT_TYPES",
    "ExtractPruningClient",
    "ExtractPruningResult",
    "payload_dict",
    "validate_result",
]