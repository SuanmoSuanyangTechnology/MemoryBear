"""GPUStack wire contract, score isolation and failure handling."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from redbear_model.emotion.contracts import (
    LEAF_TO_PRIMARY,
    PRIMARY_TO_LEAVES,
    V1_EMOTION_CODES,
    EmotionDecision,
    FastWriteEmotionResult,
    GpuStackResponse,
    normalize_emotion_leaf,
)

URL = "https://models.example/model/proxy/predict"
MODEL = "hierarchical-emotion-classifier"
DECISION = {
    "primary_label": "conflict_repair",
    "secondary_label": "impatience",
    "primary_score": 0.85,
    "secondary_score": 0.92,
}


@pytest.fixture
def configured_api_classifier(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "api"))
    from app.core.config import settings
    from app.services import fast_write_emotion_client

    monkeypatch.setattr(settings, "FAST_WRITE_EMOTION_URL", URL)
    monkeypatch.setattr(settings, "FAST_WRITE_EMOTION_API_KEY", "test-token")
    monkeypatch.setattr(settings, "FAST_WRITE_EMOTION_MODEL", MODEL)
    return fast_write_emotion_client


def test_taxonomy_normalizes_legacy_without_treating_unknown_as_neutral():
    assert len(PRIMARY_TO_LEAVES) == 7
    assert len(LEAF_TO_PRIMARY) == 30
    assert all(normalize_emotion_leaf(code) == code for code in V1_EMOTION_CODES)
    assert normalize_emotion_leaf(" Fear ") == "anxiety"
    assert normalize_emotion_leaf("surprise") == "neutral"
    assert normalize_emotion_leaf("impatience") == "impatience"
    assert normalize_emotion_leaf("unknown") is None


@pytest.mark.asyncio
async def test_gpustack_request_only_sends_current_message(monkeypatch, configured_api_classifier):
    from app.core.memory.emotion.emotion_cache import build_cache_key

    def handle(request):
        assert request.url == URL
        assert request.headers["X-GPUStack-Model"] == MODEL
        assert request.headers["Authorization"] == "Bearer test-token"
        assert json.loads(request.content) == {"current_user_message": "怎么还没完成？"}
        return httpx.Response(200, json={"final_decision": DECISION})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(configured_api_classifier, "_get_client", lambda: client)
        result = await configured_api_classifier.predict("怎么还没完成？")

    assert (result.primary_label, result.emotion) == ("conflict_repair", "impatience")
    assert result.model_dump() == {"emotion": "impatience", "score": 0.92}
    assert build_cache_key("123") == f"fastwrite:emotion:v2:{MODEL}:123"


def _install_reply_stubs(monkeypatch, leaf: str, snapshot):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services import emotion_reply_service

    predict = AsyncMock(return_value=FastWriteEmotionResult(emotion=leaf, score=0.92))
    provider = SimpleNamespace(get_default_policy_snapshot=AsyncMock(return_value=snapshot))
    monkeypatch.setattr(emotion_reply_service.emotion_resolver, "detect_emotion", predict)
    monkeypatch.setattr(emotion_reply_service, "get_plugin", lambda _: provider)
    return emotion_reply_service


@pytest.mark.asyncio
async def test_api_reply_rounds_the_score_to_four_decimals(monkeypatch):
    """接口口径四位小数；未满四位按实际值输出，失败保持 None。"""
    from unittest.mock import AsyncMock

    from app.core.memory.emotion.policy_contracts import DefaultPolicySnapshot
    from redbear_model.emotion.contracts import round_reply_score

    assert round_reply_score(0.9234134550094604) == 0.9234
    assert round_reply_score(0.92) == 0.92
    assert round_reply_score(1.0) == 1.0
    assert round_reply_score(None) is None

    snapshot = DefaultPolicySnapshot({})
    service = _install_reply_stubs(monkeypatch, "impatience", snapshot)
    service.emotion_resolver.detect_emotion = AsyncMock(
        return_value=FastWriteEmotionResult(emotion="impatience", score=0.9234134550094604)
    )
    assert (await service.resolve_emotion_reply("怎么还没完成？")).score == 0.9234

    service.emotion_resolver.detect_emotion = AsyncMock(
        return_value=FastWriteEmotionResult(emotion="impatience", score=0.9)
    )
    assert (await service.resolve_emotion_reply("怎么还没完成？")).score == 0.9

    service.emotion_resolver.detect_emotion = AsyncMock(return_value=None)
    assert (await service.resolve_emotion_reply("怎么还没完成？")).score is None


@pytest.mark.asyncio
async def test_api_reply_reads_the_leaf_policy_and_keeps_the_v1_shape(monkeypatch):
    from app.core.memory.emotion.policy_contracts import (
        DefaultPolicySnapshot,
        EmotionPolicy,
    )

    snapshot = DefaultPolicySnapshot(
        {"impatience": EmotionPolicy(tone="先处理受阻", do_list=("给出预计时间",), avoid_list=("催",))}
    )
    service = _install_reply_stubs(monkeypatch, "impatience", snapshot)

    result = await service.resolve_emotion_reply("怎么还没完成？")

    assert result.emotion_code == "impatience"
    assert result.score == 0.92
    assert (result.tone, result.do, result.avoid) == ("先处理受阻", ["给出预计时间"], ["催"])
    assert result.prompt_injection is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("leaf", sorted(LEAF_TO_PRIMARY))
async def test_api_reply_finds_a_policy_for_every_leaf(monkeypatch, leaf):
    """默认策略快照与 ontology_emotion_strategy 一样按叶子编码建键。"""
    from app.core.memory.emotion.policy_contracts import (
        DefaultPolicySnapshot,
        EmotionPolicy,
    )

    snapshot = DefaultPolicySnapshot(
        {code: EmotionPolicy(tone=f"{code} 基调") for code in LEAF_TO_PRIMARY}
    )
    service = _install_reply_stubs(monkeypatch, leaf, snapshot)

    result = await service.resolve_emotion_reply("随便一句")

    assert result.emotion_code == leaf
    assert result.tone == f"{leaf} 基调"


@pytest.mark.asyncio
async def test_api_reply_does_not_look_up_a_primary_key(monkeypatch):
    """一级编码不是策略键；按一级查会静默丢掉策略，必须保持叶子查表。"""
    from app.core.memory.emotion.policy_contracts import (
        DefaultPolicySnapshot,
        EmotionPolicy,
    )

    snapshot = DefaultPolicySnapshot({"conflict_repair": EmotionPolicy(tone="一级策略")})
    service = _install_reply_stubs(monkeypatch, "impatience", snapshot)

    result = await service.resolve_emotion_reply("怎么还没完成？")

    assert result.emotion_code == "impatience"
    assert result.tone is None
    assert result.prompt_injection is None


@pytest.mark.asyncio
async def test_detection_does_not_use_shared_bert_url(monkeypatch, configured_api_classifier):
    from app.core.config import settings
    from app.core.memory.emotion.emotion_resolver import detect_emotion

    async def unexpected_request(_message):
        pytest.fail("The former BERT URL must never be used for emotion detection")

    monkeypatch.setattr(settings, "FAST_WRITE_EMOTION_URL", "")
    monkeypatch.setattr(settings, "BERT_URL", "https://models.example/v1/rerank")
    monkeypatch.setattr(configured_api_classifier, "predict", unexpected_request)
    assert await detect_emotion("怎么还没完成？") is None


def test_legacy_bert_response_is_rejected():
    with pytest.raises(ValidationError):
        GpuStackResponse.model_validate({"top_emotion": "joy", "top_score": 0.85})


def test_cache_round_trips_leaf_and_score():
    result = FastWriteEmotionResult.model_validate_json(
        '{"emotion":"impatience","score":0.92}',
    )
    assert json.loads(result.model_dump_json()) == {"emotion": "impatience", "score": 0.92}


@pytest.mark.parametrize(("stored", "leaf"), [("fear", "anxiety"), ("surprise", "neutral")])
def test_statement_inheritance_normalizes_older_labels(configured_api_classifier, stored, leaf):
    from app.core.memory.emotion.emotion_inheritance import build_inherited_emotion

    assert build_inherited_emotion(stored, None).emotion_type == leaf


@pytest.mark.parametrize(
    "changes",
    [
        {"primary_label": "positive_affect"},
        {"secondary_label": "fear"},
        {"primary_score": 1.01},
        {"primary_score": True},
        {"secondary_score": "0.92"},
    ],
)
def test_invalid_gpustack_decisions_are_rejected(changes):
    with pytest.raises(ValidationError):
        GpuStackResponse.model_validate({"final_decision": DECISION | changes})


def test_neutral_payload_is_accepted_and_keeps_the_leaf_score():
    """GPUStack 的 neutral 只有叶子分恒为 1.0，不等于一级分也必须通过校验。"""

    decision = GpuStackResponse.model_validate(
        {
            "final_decision": {
                "primary_label": "neutral",
                "secondary_label": "neutral",
                "primary_score": 0.9999972581863403,
                "secondary_score": 1.0,
            }
        }
    ).final_decision

    result = FastWriteEmotionResult.from_decision(decision)

    assert (result.emotion, result.score) == ("neutral", 1.0)
    assert FastWriteEmotionResult.from_decision(
        EmotionDecision.model_validate(DECISION)
    ).score == 0.92


@pytest.mark.asyncio
async def test_invalid_model_payload_uses_llm_and_preserves_its_leaf_score(
    monkeypatch, configured_api_classifier,
):
    from app.core.memory.emotion.emotion_resolver import detect_emotion

    async def predict(_message):
        return GpuStackResponse.model_validate({"final_decision": {}})

    async def fallback(messages, schema):
        assert messages[-1] == ("human", "我终于理解了")
        return schema(
            primary_label="positive_acknowledgment",
            secondary_label="realization",
            primary_score=0.82,
            secondary_score=0.91,
        )

    monkeypatch.setattr(configured_api_classifier, "predict", predict)
    result = await detect_emotion("我终于理解了", 1, fallback=fallback)
    assert result.emotion == "realization"
    assert result.model_dump() == {"emotion": "realization", "score": 0.91}


@pytest.mark.asyncio
@pytest.mark.parametrize("database_available", [True, False], ids=["invalid-scores", "connection-refused"])
async def test_invalid_or_unavailable_llm_leaves_message_unclassified(
    monkeypatch, configured_api_classifier, database_available,
):
    from app.core.memory.emotion.emotion_resolver import detect_emotion

    async def predict(_message):
        raise httpx.ConnectError("model unavailable")

    async def fallback(_messages, schema):
        if not database_available:
            raise ConnectionRefusedError("database unavailable")
        return schema.model_validate(
            {"primary_label": "neutral", "secondary_label": "neutral"},
        )

    monkeypatch.setattr(configured_api_classifier, "predict", predict)
    assert await detect_emotion("帮我看看", 1, fallback=fallback) is None


@pytest.mark.asyncio
async def test_model_timeout_allows_fallback_but_external_cancellation_propagates(
    monkeypatch, configured_api_classifier,
):
    from app.core.memory.emotion.emotion_resolver import detect_emotion

    async def predict(_message):
        await asyncio.Future()

    async def fallback(_messages, _schema):
        return EmotionDecision(
            primary_label="neutral",
            secondary_label="neutral",
            primary_score=0.95,
            secondary_score=0.95,
        )

    monkeypatch.setattr(configured_api_classifier, "predict", predict)
    result = await detect_emotion("帮我看看", 0.1, fallback=fallback)
    assert result.emotion == "neutral"

    task = asyncio.create_task(
        detect_emotion("帮我看看", 1, fallback=fallback)
    )
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_gpustack_budget_is_forty_percent_and_the_llm_keeps_the_rest(monkeypatch):
    """GPUStack 只拿总预算的 40%，其余留给 LLM 兜底；没有兜底时用满总预算。"""
    from redbear_model.emotion import client as emotion_client

    budgets: list[float] = []
    real_timeout = asyncio.timeout

    def spy_timeout(delay):
        budgets.append(delay)
        return real_timeout(delay)

    async def predict(_message):
        return FastWriteEmotionResult(emotion="impatience", score=0.9)

    async def fallback(_messages, schema):
        return schema(
            primary_label="neutral",
            secondary_label="neutral",
            primary_score=0.9,
            secondary_score=0.9,
        )

    monkeypatch.setattr(asyncio, "timeout", spy_timeout)

    result = await emotion_client.classify_emotion(predict, "怎么还没好", 2.5, fallback=fallback)
    assert (result.emotion, result.score) == ("impatience", 0.9)
    assert budgets == [1.0]

    # 没有兜底时不预留份额，GPUStack 用满整段预算
    budgets.clear()
    assert await emotion_client.classify_emotion(predict, "怎么还没好", 2.5) is not None
    assert budgets == [2.5]


@pytest.mark.asyncio
async def test_llm_fallback_still_finishes_after_a_hung_gpustack_call():
    from redbear_model.emotion import client as emotion_client

    async def predict(_message):
        await asyncio.Future()

    async def fallback(_messages, schema):
        # GPUStack 吃掉 40% 后，兜底仍有约 60% 的预算可用
        await asyncio.sleep(0.2)
        return schema(
            primary_label="neutral",
            secondary_label="neutral",
            primary_score=0.9,
            secondary_score=0.9,
        )

    result = await emotion_client.classify_emotion(predict, "帮我看看", 1.0, fallback=fallback)
    assert (result.emotion, result.score) == ("neutral", 0.9)


def test_parent_filter_expands_leaves_but_a_leaf_only_expands_its_aliases():
    from redbear_model.emotion.contracts import emotion_filter_values

    assert emotion_filter_values("anxiety") == ("anxiety", "fear")
    assert emotion_filter_values("emotional_support") == (
        "sadness", "loneliness", "anxiety", "guilt", "embarrassment", "fear",
    )
    assert emotion_filter_values("neutral") == ("neutral", "surprise")
    assert emotion_filter_values("unknown") == ()


def test_statement_keeps_leaf_strength_and_matches_new_leaf_keywords(configured_api_classifier):
    from app.core.memory.emotion.emotion_buckets import match_emotion_keywords
    from app.core.memory.emotion.emotion_inheritance import build_inherited_emotion

    assert build_inherited_emotion("impatience", 0.923456).emotion_intensity == 0.9235
    assert match_emotion_keywords("等太久了，快点吧", "impatience") == ["等太久", "快点"]
