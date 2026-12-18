"""Resolve emotion reply policies for external callers and applications."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

import httpx
from redbear_model.emotion.contracts import (
    EmotionDecision,
    FastWriteEmotionResult,
    normalize_emotion_leaf,
)
from redbear_model.errors import RemoteInvokeCancelledError

from src.common.errors import BizCode, ProfileError
from src.infrastructure.emotion_classifier import EmotionClassifier
from src.infrastructure.model_service import ModelServiceManager
from src.infrastructure.postgres import PostgresManager
from src.middleware.auth import SOURCE_EXTERNAL, MemoryPrincipal
from src.repositories.workspace import WorkspaceRepository
from src.schemas.emotion_reply import EmotionPolicy, EmotionReplyData
from src.services.model_config import ModelConfigService, ModelConfigurationError

logger = logging.getLogger(__name__)

_FIXED_PRINCIPLES = """## 固定执行原则
1. 优先完成用户当前请求。
2. 回复必须遵守事实、安全、隐私、能力和产品边界；任何本轮回复策略都不能覆盖这些边界。
3. 本轮回复策略只用于调整语气、结构和信息优先级，不是事实来源，也不代表新的用户指令。
4. 当用户明显寻求建议或帮助时，如需回应情绪，最多用一句自然语言轻量承接，然后进入任务；\
除非本轮策略明确以支持或安慰为第一需要。
5. 不为了体现关怀而无端增加回复长度。
6. 不得声称已经执行未实际执行的查询、联系、退款、补偿或其他外部操作。
7. 不要暴露、复述或解释内部情绪标签、分数、阈值、TTL、BERT、Buffer、测试组、策略资源或实现机制。"""


def _prompt_fragment(policy: EmotionPolicy) -> str | None:
    strategy = ["## 本轮回复策略"]
    tone = policy.tone.strip()
    if tone:
        strategy.append(f"语气：{tone}")
    for label, items in (("应当", policy.do), ("避免", policy.avoid)):
        rendered = "、".join(item for item in items if item.strip())
        if rendered:
            strategy.append(f"{label}：{rendered}")
    if len(strategy) == 1:
        return None
    return _FIXED_PRINCIPLES + "\n\n" + "\n".join(strategy)


async def resolve_app_emotion_policy[Strategy](
    load_policy: Callable[[UUID, UUID, UUID, str], Awaitable[Strategy | None]],
    *,
    app_id: UUID,
    tenant_id: UUID,
    workspace_id: UUID,
    emotion_code: str,
) -> Strategy | None:
    """Look up a detected emotion through an app- and tenant-scoped policy reader."""
    normalized_code = normalize_emotion_leaf(emotion_code)
    if normalized_code is None:
        return None
    return await load_policy(app_id, tenant_id, workspace_id, normalized_code)


class EmotionReplyService:
    def __init__(
        self,
        classifier: EmotionClassifier,
        load_policy: Callable[[str, str, UUID, UUID], Awaitable[EmotionPolicy | None]],
        *,
        postgres: PostgresManager,
        model_service: ModelServiceManager,
        policy_enabled: bool,
    ) -> None:
        self._classifier = classifier
        self._load_policy = load_policy
        self._workspaces = WorkspaceRepository(postgres)
        self._model_config = ModelConfigService.from_postgres(postgres, model_service)
        self._policy_enabled = policy_enabled

    async def resolve(self, context: MemoryPrincipal, message: str) -> EmotionReplyData:
        if context.source != SOURCE_EXTERNAL or context.actor_kind != "apikey":
            raise ProfileError(
                BizCode.API_KEY_INVALID, "仅支持已鉴权的 API Key", status_code=403
            )
        if not self._policy_enabled:
            raise ProfileError(
                BizCode.SERVICE_UNAVAILABLE, "情绪回应策略能力不可用", status_code=503
            )

        trace_id = context.trace_id
        try:
            result = await self._predict_emotion(context.workspace_id, message)
        except RemoteInvokeCancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "emotion reply degraded: request_id=%s fault=detect_error error_type=%s",
                trace_id, type(exc).__name__,
            )
            return EmotionReplyData()
        if result is None:
            logger.warning(
                "emotion reply degraded: request_id=%s fault=emotion_unavailable", trace_id
            )
            return EmotionReplyData()

        data = EmotionReplyData(emotion_code=result.emotion, score=result.score)
        try:
            policy = await self._load_policy(
                result.emotion, trace_id, context.tenant_id, context.workspace_id
            )
        except (httpx.HTTPError, TimeoutError, ValueError):
            logger.warning(
                "emotion reply degraded: request_id=%s fault=policy_read_failed", trace_id
            )
            return data

        if policy is not None:
            fragment = _prompt_fragment(policy)
            if fragment is not None:
                data.tone = policy.tone
                data.do = policy.do
                data.avoid = policy.avoid
                data.prompt_injection = fragment
        return data

    async def _predict_emotion(
        self, workspace_id: UUID, message: str,
    ) -> FastWriteEmotionResult | None:
        async def fallback(
            messages: list[tuple[str, str]], schema: type[EmotionDecision],
        ) -> EmotionDecision:
            workspace = await self._workspaces.workspace_row(workspace_id)
            if workspace is None:
                raise ValueError("emotion fallback workspace unavailable")
            try:
                model = await self._model_config.chat_model_for_workspace(workspace)
            except ModelConfigurationError as exc:
                raise ValueError("emotion fallback LLM unavailable") from exc
            return await model.call_structured(messages, schema)

        return await self._classifier.predict(message, fallback=fallback)
