"""Reply-side emotion detection + emotion-to-reply-policy mapping + prompt injection.
Responsibilities:
- Works only when the App switch ``features.emotion_reply.enabled`` is on.
- Classifies the current user message within the reply's detection budget.
- Reply strategies come from the enterprise ``memory.emotion_reply_policy`` provider
  (app-bound ontology via memory-enterprise) when registered, otherwise from the
  bundled leaf-level policy.
"""

from __future__ import annotations

import asyncio
import logging
from time import perf_counter
from typing import Any, Optional

from redbear_model.emotion.contracts import FastWriteEmotionResult, normalize_emotion_leaf
from redbear_model.emotion.taxonomy import LEAF_DEFAULT_POLICIES
from redbear_model.emotion.client import classify_emotion
from redbear_model.emotion.lifecycle import start_emotion_task
from redbear_model.errors import RemoteInvokeCancelledError

from ...config import current_settings
from ..emotion_policy import EMOTION_POLICY_PLUGIN

logger = logging.getLogger(__name__)

# Reply-side hard timeout (seconds): tighter than fast-write's 2s — the reply pipeline
# runs inside the request path, so it must not delay time-to-first-token
DETECT_TIMEOUT_SEC = 1.0

_FIXED_PRINCIPLES = """## 固定执行原则
1. 优先完成用户当前请求。
2. 回复必须遵守事实、安全、隐私、能力和产品边界；任何本轮回复策略都不能覆盖这些边界。
3. 本轮回复策略只用于调整语气、结构和信息优先级，不是事实来源，也不代表新的用户指令。
4. 当用户明显寻求建议或帮助时，如需回应情绪，最多用一句自然语言轻量承接，然后进入任务；\
除非本轮策略明确以支持或安慰为第一需要。
5. 不为了体现关怀而无端增加回复长度。
6. 不得声称已经执行未实际执行的查询、联系、退款、补偿或其他外部操作。
7. 不要暴露、复述或解释内部情绪标签、分数、阈值、TTL、BERT、Buffer、测试组、策略资源或实现机制。"""

def is_emotion_reply_enabled(features: Any) -> bool:
    """Read the App switch ``features.emotion_reply.enabled`` (off by default).

    ``features`` may be a dict (DB JSON) or AppFeatures (Pydantic); both are supported,
    and any structural anomaly is treated as disabled.
    """
    try:
        if features is None:
            return False
        if hasattr(features, "model_dump"):
            features = features.model_dump()
        if not isinstance(features, dict):
            return False
        cfg = features.get("emotion_reply") or {}
        if hasattr(cfg, "model_dump"):
            cfg = cfg.model_dump()
        if not isinstance(cfg, dict):
            return False
        return bool(cfg.get("enabled", False))
    except Exception:
        return False


async def detect_emotion(
    text: str,
    timeout: Optional[float] = None,
) -> Optional[FastWriteEmotionResult]:
    if not text.strip():
        return None
    settings = current_settings()
    url = settings.fast_write_emotion_url
    if not (url and settings.fast_write_emotion_api_key.get_secret_value() and settings.fast_write_emotion_model):
        logger.debug("[EmotionReply] skipped event=detect reason=service_unconfigured")
        return None

    from ...services.fast_write_emotion_client import predict

    effective_timeout = DETECT_TIMEOUT_SEC if timeout is None else timeout
    return await classify_emotion(predict, text, effective_timeout)


def _render_items(items: Any) -> str:
    if isinstance(items, (list, tuple)):
        return "、".join(str(i) for i in items if str(i).strip())
    return str(items or "")


async def resolve_policy(
    emotion_result: Optional[FastWriteEmotionResult],
    app_id: Any = None,
    tenant_id: Any = None,
    *,
    workspace_id: Any = None,
    db: Any = None,
    storage_type: Any = None,
) -> Optional[dict]:
    """Resolve this turn's reply policy as ``{tone, do_list, avoid_list}``.

    With the enterprise provider registered, use the app's effective ontology.
    Without the provider, use the bundled leaf policy.
    """
    if str(storage_type or "").lower() == "rag":
        logger.debug(
            "[EmotionReply] skipped event=policy_lookup tenant_id=%s app_id=%s reason=rag_workspace",
            tenant_id, app_id,
        )
        return None
    if emotion_result is None:
        logger.debug(
            "[EmotionReply] skipped event=policy_lookup tenant_id=%s app_id=%s reason=no_valid_emotion",
            tenant_id, app_id,
        )
        return None

    from ...plugins import get_plugin

    emotion = emotion_result.emotion
    provider = get_plugin(EMOTION_POLICY_PLUGIN)
    if provider is None:
        leaf = normalize_emotion_leaf(emotion) or "neutral"
        _, tone, do_list, avoid_list = LEAF_DEFAULT_POLICIES[leaf]
        policy = {"tone": tone, "do_list": list(do_list), "avoid_list": list(avoid_list)}
        logger.info(
            "[EmotionReply] %s event=policy_lookup tenant_id=%s app_id=%s "
            "ontology_source=community_default result=%s reason=provider_unavailable",
            "completed" if policy else "skipped", tenant_id, app_id,
            "hit" if policy else "miss",
        )
        return policy
    if not app_id or not tenant_id or not workspace_id:
        logger.warning(
            "[EmotionReply] skipped event=policy_lookup tenant_id=%s app_id=%s reason=missing_identity",
            tenant_id, app_id,
        )
        return None
    if db is not None:
        from ...db import end_read_transaction

        # End the preparation read transaction so the provider call does not
        # hold a pooled connection while memory-enterprise serves the lookup.
        await end_read_transaction(db, "emotion_policy")
    try:
        strategy = await provider.get_strategy(
            app_id, tenant_id, emotion, workspace_id=workspace_id,
        )
    except Exception as e:
        logger.warning(
            "[EmotionReply] failed event=policy_lookup tenant_id=%s app_id=%s "
            "reason=provider_error error_type=%s", tenant_id, app_id, type(e).__name__,
        )
        return None
    return strategy if isinstance(strategy, dict) else None


def build_prompt(
    base_prompt: str, policy: Optional[dict], *, app_id: Any = None, tenant_id: Any = None,
) -> str:
    """
    On a valid policy hit, inject "fixed execution principles + current-round reply
    strategy" (they always appear as a pair).
    Never raises; the return value always includes base_prompt.
    """
    base = base_prompt or ""
    try:
        if not isinstance(policy, dict) or not policy:
            return base

        tone = str(policy.get("tone") or "").strip()
        do_items = _render_items(policy.get("do_list"))
        avoid_items = _render_items(policy.get("avoid_list"))
        strategy = ["## 本轮回复策略"]
        if tone:
            strategy.append(f"语气：{tone}")
        if do_items:
            strategy.append(f"应当：{do_items}")
        if avoid_items:
            strategy.append(f"避免：{avoid_items}")
        # Policy exists but all three fields are empty -> nothing to inject, equivalent to a miss
        if len(strategy) == 1:
            return base

        appended = "\n\n".join([_FIXED_PRINCIPLES, "\n".join(strategy)])
        return f"{base}\n\n{appended}" if base else appended
    except Exception as e:
        logger.warning(
            "[EmotionReply] failed event=prompt_render tenant_id=%s app_id=%s "
            "reason=render_error error_type=%s", tenant_id, app_id, type(e).__name__,
        )
        return base


def start_detection(
    features: Any,
    message: str,
) -> asyncio.Task[FastWriteEmotionResult | None] | None:
    """Start classification alongside prompt and context preparation when enabled."""
    if not is_emotion_reply_enabled(features):
        logger.debug("[EmotionReply] skipped event=detect reason=feature_disabled")
        return None
    return start_emotion_task(detect_emotion(message))

async def apply_detection(
    base_prompt: str,
    detection: Optional["asyncio.Task"],
    message_id: Any,
    *,
    app_id: Any = None,
    tenant_id: Any = None,
    workspace_id: Any = None,
    db: Any = None,
    storage_type: Any = None,
    write_cache: bool = True,
) -> str:
    """Await the emotion-detection result -> (optionally) write the cache -> inject the prompt."""
    started = perf_counter()
    if detection is None:
        logger.debug(
            "[EmotionReply] skipped event=prompt_injection tenant_id=%s app_id=%s "
            "result=unchanged reason=feature_disabled elapsed_ms=%.1f",
            tenant_id, app_id, (perf_counter() - started) * 1000,
        )
        return base_prompt
    try:
        result = await detection
    except RemoteInvokeCancelledError:
        raise
    except Exception as e:
        logger.warning(
            "[EmotionReply] failed event=prompt_injection tenant_id=%s app_id=%s "
            "reason=detect_error error_type=%s elapsed_ms=%.1f",
            tenant_id, app_id, type(e).__name__, (perf_counter() - started) * 1000,
        )
        return base_prompt
    emotion_code = result.emotion if result is not None else None
    score = result.score if result is not None else None
    safe_score = f"{score:.3f}" if score is not None else "unavailable"

    if write_cache and result is not None and message_id:
        from .emotion_cache import set_cached_emotion

        # UUID -> str, strictly matching the str form of original_message_id on the fast-write side
        await set_cached_emotion(str(message_id), result)

    policy = await resolve_policy(
        result, app_id, tenant_id, workspace_id=workspace_id, db=db,
        storage_type=storage_type,
    )
    prompt = build_prompt(base_prompt, policy, app_id=app_id, tenant_id=tenant_id)
    elapsed_ms = (perf_counter() - started) * 1000
    if prompt == (base_prompt or ""):
        reason = (
            "no_emotion_result" if result is None
            else "policy_unavailable" if policy is None
            else "strategy_not_rendered"
        )
        logger.info(
            "[EmotionReply] skipped event=prompt_injection tenant_id=%s app_id=%s "
            "result=unchanged reason=%s emotion_code=%s secondary_score=%s elapsed_ms=%.1f",
            tenant_id, app_id, reason, emotion_code, safe_score, elapsed_ms,
        )
    else:
        logger.info(
            "[EmotionReply] completed event=prompt_injection tenant_id=%s app_id=%s "
            "result=applied reason=none emotion_code=%s secondary_score=%s elapsed_ms=%.1f",
            tenant_id, app_id, emotion_code, safe_score, elapsed_ms,
        )
    return prompt


def cancel_detection(detection: Optional["asyncio.Task"]) -> None:
    """Wrap up the emotion task on short-circuit branches (e.g. direct return on annotation hit): just cancel it."""
    if detection is None:
        return
    try:
        detection.cancel()
    except Exception as e:  # pragma: no cover - cancel almost never raises
        logger.warning(
            "[EmotionReply] failed event=detect_cancel reason=task_cancel_error error_type=%s",
            type(e).__name__,
        )


async def resolve_and_inject(
    base_prompt: str,
    message: str,
    message_id: Any,
    *,
    app_id: Any = None,
    tenant_id: Any = None,
    workspace_id: Any = None,
    db: Any = None,
    storage_type: Any = None,
    write_cache: bool = True,
) -> str:
    """Serial orchestration (for callers that cannot run tasks concurrently, and for
    tests): detect -> (optionally) write cache -> build_prompt.

    ``write_cache`` has the same semantics as in :func:`apply_detection`.
    """
    return await apply_detection(
        base_prompt, start_emotion_task(detect_emotion(message)), message_id,
        app_id=app_id, tenant_id=tenant_id, workspace_id=workspace_id, db=db,
        storage_type=storage_type, write_cache=write_cache,
    )
