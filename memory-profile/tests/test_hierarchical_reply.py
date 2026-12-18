from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from redbear_model.emotion.contracts import LEAF_TO_PRIMARY, FastWriteEmotionResult

from src.middleware.auth import SOURCE_EXTERNAL, MemoryPrincipal
from src.schemas.emotion_reply import EmotionPolicy
from src.services.emotion_reply import EmotionReplyService


@pytest.mark.asyncio
async def test_reply_score_keeps_four_decimals_at_the_api_boundary():
    """接口口径四位小数；不足四位按实际值，识别失败保持 None。"""
    classifier = SimpleNamespace(
        predict=AsyncMock(
            return_value=FastWriteEmotionResult(emotion="impatience", score=0.9234134550094604)
        ),
    )
    service = EmotionReplyService(
        classifier, AsyncMock(return_value=None), postgres=SimpleNamespace(),
        model_service=SimpleNamespace(), policy_enabled=True,
    )
    principal = MemoryPrincipal(
        actor_id=uuid4(), tenant_id=uuid4(), workspace_id=uuid4(), trace_id="test",
        source=SOURCE_EXTERNAL, actor_kind="apikey",
    )

    assert (await service.resolve(principal, "还要等多久？")).score == 0.9234

    classifier.predict = AsyncMock(
        return_value=FastWriteEmotionResult(emotion="impatience", score=0.9)
    )
    assert (await service.resolve(principal, "还要等多久？")).score == 0.9

    classifier.predict = AsyncMock(return_value=None)
    assert (await service.resolve(principal, "还要等多久？")).score is None


@pytest.mark.asyncio
@pytest.mark.parametrize("leaf", sorted(LEAF_TO_PRIMARY))
async def test_v1_reply_returns_each_leaf_and_loads_its_leaf_strategy(leaf):
    classifier = SimpleNamespace(
        predict=AsyncMock(return_value=FastWriteEmotionResult(emotion=leaf, score=0.9)),
    )
    load_policy = AsyncMock(return_value=EmotionPolicy(tone="先处理受阻", do=[], avoid=[]))
    service = EmotionReplyService(
        classifier, load_policy, postgres=SimpleNamespace(), model_service=SimpleNamespace(),
        policy_enabled=True,
    )
    principal = MemoryPrincipal(
        actor_id=uuid4(), tenant_id=uuid4(), workspace_id=uuid4(), trace_id="test",
        source=SOURCE_EXTERNAL, actor_kind="apikey",
    )

    result = await service.resolve(principal, "还要等多久？")

    load_policy.assert_awaited_once_with(
        leaf, principal.trace_id, principal.tenant_id, principal.workspace_id,
    )
    assert result.emotion_code == leaf
    assert result.score == 0.9
    assert "先处理受阻" in result.prompt_injection


@pytest.mark.asyncio
@pytest.mark.parametrize(("leaf", "primary"), list(LEAF_TO_PRIMARY.items()))
async def test_v1_reply_never_passes_a_primary_code_to_the_leaf_reader(leaf, primary):
    """一级编码不是策略键；后端 resolve_default_emotion_policy 会把它归一为 None。"""
    classifier = SimpleNamespace(
        predict=AsyncMock(return_value=FastWriteEmotionResult(emotion=leaf, score=0.9)),
    )
    load_policy = AsyncMock(return_value=None)
    service = EmotionReplyService(
        classifier, load_policy, postgres=SimpleNamespace(), model_service=SimpleNamespace(),
        policy_enabled=True,
    )
    principal = MemoryPrincipal(
        actor_id=uuid4(), tenant_id=uuid4(), workspace_id=uuid4(), trace_id="test",
        source=SOURCE_EXTERNAL, actor_kind="apikey",
    )

    result = await service.resolve(principal, "还要等多久？")

    sent = load_policy.await_args.args[0]
    assert sent == leaf
    assert sent != primary or leaf == primary
    assert result.tone is None
