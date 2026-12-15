"""Pipeline wiring of the retrieval summary outcome (API host side).

Mirror of ``memory-profile/tests/test_retrieval_summary_pipeline.py``: the
summary call still produces the answer (`content_str`), and only its own
successful text is attached to the merged result as ``generated_summary`` — after
the L0 merge, so the profile block or a sub-query can never supply one.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.core.memory.enums import Neo4jNodeType
from app.core.memory.models.service_models import Memory, MemorySearchResult
from app.core.memory.pipelines.memory_read import ReadPipeLine
from app.core.memory.read_services.generate_engine import query_preprocessor
from app.core.memory.read_services.generate_engine.retrieval_summary import (
    SummaryOutcome,
)

_TEXT = "用户短途出差通常坐高铁，去杭州时偏好上午的车次。"


class _FakeSummaryProcessor:
    def __init__(self, outcome: SummaryOutcome) -> None:
        self._outcome = outcome
        self.calls = 0

    async def summary(self, *args, **kwargs) -> SummaryOutcome:
        self.calls += 1
        return self._outcome


class _FakeSession:
    def __init__(self, memories: list) -> None:
        self._memories = memories

    async def hybrid_search(self, query, limit):
        return MemorySearchResult(memories=list(self._memories))

    async def relation_search(self, query):
        return MemorySearchResult(memories=[])


def _item(content: str, node_id: str) -> Memory:
    return Memory(
        source=Neo4jNodeType.MEMORYSUMMARY,
        score=0.9,
        content=content,
        data={"id": node_id, "content": content},
        query="我出差通常坐什么车？",
        id=node_id,
    )


def _pipeline(monkeypatch, *, l0: MemorySearchResult | None = None) -> ReadPipeLine:
    pipeline = ReadPipeLine.__new__(ReadPipeLine)
    pipeline.ctx = SimpleNamespace(
        end_user_id="user-1", language="zh", memory_config=None
    )
    pipeline._run_started_at = 0.0
    pipeline._notification_error = None
    pipeline._retrieval_operation_id = ""
    pipeline._llm_client = object()

    async def _load_profile(include_metadata):
        return l0 or MemorySearchResult(memories=[])

    async def _search_service(includes=None, *, enable_rerank=False, **kwargs):
        return _FakeSession([_item("用户上次出差坐了高铁。", "s1")])

    async def _llm():
        return object()

    async def _emit_stage(stage, data):
        return None

    async def _split(query, history, memory_l0_str, llm_client, on_error=None):
        return [query]

    pipeline._load_profile = _load_profile  # type: ignore[method-assign]
    pipeline._get_search_service = _search_service  # type: ignore[method-assign]
    pipeline._get_llm_client = _llm  # type: ignore[method-assign]
    pipeline._emit_stage = _emit_stage  # type: ignore[method-assign]
    monkeypatch.setattr(
        query_preprocessor.QueryPreprocessor, "split", staticmethod(_split)
    )
    return pipeline


def _patch_summary(monkeypatch, processor: _FakeSummaryProcessor) -> None:
    from app.core.memory.pipelines import memory_read as module

    monkeypatch.setattr(module.RetrievalSummaryProcessor, "summary", processor.summary)


@pytest.mark.parametrize("reader", ["_deep_read", "_normal_read"])
async def test_successful_summary_feeds_answer_and_card_candidate(monkeypatch, reader):
    processor = _FakeSummaryProcessor(
        SummaryOutcome(answer_text=_TEXT, generated_summary=_TEXT)
    )
    _patch_summary(monkeypatch, processor)
    pipeline = _pipeline(monkeypatch)

    result = await getattr(pipeline, reader)("我出差通常坐什么车？", [], 10, None)

    assert result.content_str == _TEXT
    assert result.generated_summary == _TEXT
    assert processor.calls == 1


async def test_fallback_answer_is_kept_without_a_card_candidate(monkeypatch):
    processor = _FakeSummaryProcessor(SummaryOutcome(answer_text="原始对话内容"))
    _patch_summary(monkeypatch, processor)
    pipeline = _pipeline(monkeypatch)

    result = await pipeline._normal_read("q", [], 10, None)

    assert result.content_str == "原始对话内容"
    assert result.generated_summary is None


async def test_skipped_summary_makes_no_call_and_no_candidate(monkeypatch):
    calls = {"count": 0}

    async def _summary(*args, **kwargs):
        calls["count"] += 1
        return SummaryOutcome(answer_text="x", generated_summary="x")

    from app.core.memory.pipelines import memory_read as module

    monkeypatch.setattr(module.RetrievalSummaryProcessor, "summary", _summary)
    pipeline = _pipeline(monkeypatch)

    result = await pipeline._deep_read("q", [], 10, None, skip_summary=True)

    assert calls["count"] == 0
    assert result.content_str == ""
    assert result.generated_summary is None


async def test_candidate_is_not_inherited_from_the_merged_profile_block(monkeypatch):
    processor = _FakeSummaryProcessor(
        SummaryOutcome(answer_text=_TEXT, generated_summary=_TEXT)
    )
    _patch_summary(monkeypatch, processor)
    l0 = MemorySearchResult(memories=[_item("用户画像摘要", "profile")])
    pipeline = _pipeline(monkeypatch, l0=l0)

    result = await pipeline._deep_read("q", [], 10, None)

    assert result.generated_summary == _TEXT
    assert any(memory.id == "profile" for memory in result.memories)


async def test_merge_drops_a_candidate_from_the_left_operand(monkeypatch):
    processor = _FakeSummaryProcessor(SummaryOutcome(answer_text="原始对话内容"))
    _patch_summary(monkeypatch, processor)
    l0 = MemorySearchResult(memories=[], generated_summary="画像里的旧总结")
    pipeline = _pipeline(monkeypatch, l0=l0)

    result = await pipeline._deep_read("q", [], 10, None)

    assert result.generated_summary is None
