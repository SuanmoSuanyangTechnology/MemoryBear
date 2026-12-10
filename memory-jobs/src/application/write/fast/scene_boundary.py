"""Scene-boundary context and decision (ported from the API).

The API's ``SceneBoundaryService.prepare_context`` reads the current user message,
its stream's previous valid message, the previous SHIFTED boundary and the recent
user history, then applies hard rules before asking the BERT continuity model.
This module keeps the decision rules pure and pushes all SQL to a store port.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

CONTINUE = "CONTINUE"
SHIFTED = "SHIFTED"
BERT_FAILED_CONTINUE = "BERT_FAILED_CONTINUE"
#: BERT failed and the LLM fallback could not answer either. Distinct from
#: ``BERT_FAILED_CONTINUE`` because reusing it points a reader at the wrong
#: component: the BERT call is only the cause, the missing answer is the fallback's.
LLM_FALLBACK_FAILED_CONTINUE = "LLM_FALLBACK_FAILED_CONTINUE"


@dataclass(frozen=True, slots=True)
class SceneThresholds:
    #: Defaults mirror the API's ``MemoryConfig`` schema.
    history_window_size: int = 4
    idle_timeout_seconds: int = 86400
    max_turns: int = 10
    min_turns: int = 2
    continuity_threshold: float = 0.8


@dataclass(frozen=True, slots=True)
class SceneContext:
    end_user_id: str
    current_message_id: str
    current_content: str
    previous_shifted_message_id: str | None
    history_user_messages: tuple[str, ...]
    direct_decision: str | None


def decide_direct(
    raw: dict[str, Any], thresholds: SceneThresholds
) -> str | None:
    """Apply the API's hard rules; ``None`` means "ask BERT"."""

    if raw.get("existing_boundary") is not None:
        return str(raw["existing_boundary"])
    if raw.get("previous_shifted_message_id") is None:
        return SHIFTED
    previous_created = raw.get("previous_message_created_at")
    current_created = raw.get("current_created_at")
    if previous_created is not None and current_created is not None:
        idle = (current_created - previous_created).total_seconds()
        if idle >= thresholds.idle_timeout_seconds:
            return SHIFTED
    turns = int(raw.get("current_scene_turn_count") or 0)
    if turns >= thresholds.max_turns:
        return SHIFTED
    if turns < thresholds.min_turns:
        return CONTINUE
    return None


def build_context(
    raw: dict[str, Any],
    *,
    end_user_id: str,
    message_id: str,
    thresholds: SceneThresholds,
) -> SceneContext:
    return SceneContext(
        end_user_id=end_user_id,
        current_message_id=message_id,
        current_content=str(raw.get("current_content") or ""),
        previous_shifted_message_id=raw.get("previous_shifted_message_id"),
        history_user_messages=tuple(raw.get("history_user_messages") or ()),
        direct_decision=decide_direct(raw, thresholds),
    )


def _degrade(
    context: SceneContext,
    fallback: Callable[[SceneContext], str] | None,
) -> str:
    """Ask the LLM fallback, or keep the API's BERT-only degradation."""

    if fallback is None:
        return BERT_FAILED_CONTINUE
    try:
        return fallback(context)
    except Exception as exc:  # noqa: BLE001 - a broken fallback must not fail the unit
        logger.warning(
            "scene boundary fallback raised message_id=%s error_type=%s",
            context.current_message_id,
            type(exc).__name__,
        )
        return LLM_FALLBACK_FAILED_CONTINUE


def resolve_decision(
    context: SceneContext | None,
    *,
    thresholds: SceneThresholds,
    predict: Callable[[Sequence[str], str], float] | None,
    fallback: Callable[[SceneContext], str] | None = None,
) -> str | None:
    """Return the final boundary decision (``None`` when there is no context)."""

    if context is None:
        return None
    if context.direct_decision is not None:
        return context.direct_decision
    if predict is None:
        # No BERT endpoint configured is an outage like any other, so the
        # semantic fallback gets the same chance the API gives it.
        return _degrade(context, fallback)
    try:
        score = predict(context.history_user_messages, context.current_content)
    except Exception as exc:  # noqa: BLE001 - API parity: degrade to CONTINUE
        # The API logs the degradation (`[FastWrite] Scene BERT failed`) so a
        # persistent BERT outage is visible instead of silently pinning every
        # message to CONTINUE.
        logger.warning(
            "scene continuity degraded message_id=%s error_type=%s",
            context.current_message_id,
            type(exc).__name__,
        )
        return _degrade(context, fallback)
    if not isinstance(score, (int, float)) or not math.isfinite(score):
        logger.warning(
            "scene continuity returned a non-finite score message_id=%s score=%r",
            context.current_message_id,
            score,
        )
        return _degrade(context, fallback)
    return CONTINUE if score > thresholds.continuity_threshold else SHIFTED


__all__ = [
    "BERT_FAILED_CONTINUE",
    "CONTINUE",
    "LLM_FALLBACK_FAILED_CONTINUE",
    "SHIFTED",
    "SceneContext",
    "SceneThresholds",
    "build_context",
    "decide_direct",
    "resolve_decision",
]
