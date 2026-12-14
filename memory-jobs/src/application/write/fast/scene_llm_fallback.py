"""Deadline-bound LLM fallback for the fast-write scene boundary.

Port of the API's ``scene_llm_fallback``: the same shared wall-clock budget, the
same JSON answer contract and the same bounded retries. Two things differ
because this side is synchronous — the model is a blocking ``ChatModel`` and the
deadline is checked between attempts instead of cancelling a task.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from src.application.ports.shared.chat_model import ChatModel
from src.application.ports.shared.prompts import PromptCatalog
from src.application.write.fast.scene_boundary import (
    CONTINUE,
    LLM_FALLBACK_FAILED_CONTINUE,
    SHIFTED,
    SceneContext,
)

logger = logging.getLogger(__name__)

#: Characters of the model's previous answer echoed back with a validation
#: error. Locating a format error needs no more, and the cap bounds both token
#: cost and the length of any instruction-like text getting a second pass.
MAX_PREVIOUS_OUTPUT_CHARS = 500


class SceneDecisionOutput(BaseModel):
    """The answer contract: one field, one of two values.

    ``extra="forbid"`` matches the API's parser, which rejects an object carrying
    anything besides ``decision``: a model that pads its answer must cost an
    attempt, not slip through.

    ``decision`` stays a plain ``str`` on purpose. A ``Literal`` would make
    pydantic raise on a bad value without carrying the answer back, so the retry
    could not show the model what it actually said. Validating in ``_decision``
    keeps the rejected text available for the feedback round.
    """

    model_config = ConfigDict(extra="forbid")

    decision: str


def predict_with_llm(
    context: SceneContext,
    *,
    llm_factory: Callable[[float], ChatModel],
    prompts: PromptCatalog,
    deadline: float,
    max_retries: int,
    call_timeout_seconds: float,
) -> str:
    """Return ``CONTINUE``/``SHIFTED``, or the give-up sentinel.

    ``max_retries`` counts attempts *after* the first one, so the model is called
    at most ``max_retries + 1`` times. A call failure and a rejected answer share
    that budget; ``deadline`` (a ``time.monotonic()`` value) is the second cap and
    whichever binds first wins.

    ``llm_factory`` receives each attempt's remaining budget, so one slow call can
    never overrun the deadline by a full ``call_timeout_seconds``: the configured
    timeout bounds a single call, the deadline bounds the whole fallback.
    """

    attempts = max(0, max_retries) + 1
    previous_output: str | None = None
    validation_error: str | None = None

    for attempt in range(1, attempts + 1):
        if time.monotonic() >= deadline:
            log_gave_up(context, attempt - 1, "deadline")
            return LLM_FALLBACK_FAILED_CONTINUE
        try:
            # Rendering stays inside the try: a missing or broken template is a
            # fallback failure and has to stay countable, not escape unlogged.
            prompt = prompts.scene_boundary_decision(
                list(context.history_user_messages),
                context.current_content,
                previous_output=previous_output,
                validation_error=validation_error,
            )
            remaining = max(1.0, min(call_timeout_seconds, deadline - time.monotonic()))
            answer = llm_factory(remaining).call_structured(
                prompt, SceneDecisionOutput, strict=True
            )
        except Exception as exc:  # noqa: BLE001 - every failure costs one attempt
            # Exception text can echo the request, so only its type is logged.
            # A structured-output validation error is the one case worth echoing:
            # its message carries the model's own rejected answer, and feeding it
            # back is what makes the retry different from re-asking blindly.
            previous_output, validation_error = _failure_feedback(exc)
            logger.warning(
                "scene boundary llm attempt failed message_id=%s attempt=%d/%d error_type=%s",
                context.current_message_id,
                attempt,
                attempts,
                type(exc).__name__,
            )
            continue
        if time.monotonic() >= deadline:
            # The call finished after its budget: an answer nobody was waiting for
            # must not be persisted.
            log_gave_up(context, attempt, "deadline")
            return LLM_FALLBACK_FAILED_CONTINUE
        decision = _decision(answer)
        if decision is None:
            previous_output = _clip(_as_text(answer))
            validation_error = "answer must be a JSON object with decision CONTINUE or SHIFTED"
            logger.warning(
                "scene boundary llm answer rejected message_id=%s attempt=%d/%d reason=invalid_value",
                context.current_message_id,
                attempt,
                attempts,
            )
            continue
        return decision

    log_gave_up(context, attempts, "retry_limit")
    return LLM_FALLBACK_FAILED_CONTINUE


def _failure_feedback(exc: Exception) -> tuple[str | None, str]:
    """What the next attempt is told about the failure."""

    if isinstance(exc, ValidationError):
        return _clip(str(exc)), "answer must be exactly one field: decision"
    return None, f"call failed: {type(exc).__name__}"


def _decision(answer: Any) -> str | None:
    value = answer.get("decision") if isinstance(answer, dict) else getattr(answer, "decision", None)
    return value if value in (CONTINUE, SHIFTED) else None


def _as_text(answer: Any) -> str:
    if isinstance(answer, BaseModel):
        return answer.model_dump_json()
    if isinstance(answer, dict):
        return json.dumps(answer, ensure_ascii=False)
    return str(answer)


def _clip(text: str) -> str:
    return text[:MAX_PREVIOUS_OUTPUT_CHARS]


def log_gave_up(context: SceneContext, attempts: int, reason: str) -> None:
    """One line per give-up, on every path — a failure must stay countable."""

    logger.warning(
        "scene boundary llm gave up message_id=%s attempts=%d reason=%s",
        context.current_message_id,
        attempts,
        reason,
    )


__all__ = [
    "MAX_PREVIOUS_OUTPUT_CHARS",
    "SceneDecisionOutput",
    "log_gave_up",
    "predict_with_llm",
]
