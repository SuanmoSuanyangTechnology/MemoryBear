"""Test retrieval display through the service entry points."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.core.memory.enums import Neo4jNodeType
from app.core.memory.models.service_models import Memory, MemorySearchResult
from app.core.memory.read_services.generate_engine.retrieval_summary import (
    RetrievalSummaryProcessor,
)
from app.services import memory_retrieval_display_queue as queue
from app.services.memory_retrieval_display_service import build_retrieve_snapshot

_TEXT = "用户短途出差通常坐高铁，去杭州时偏好上午的车次。"


def _summary_item(content: str, *, score: float = 0.9, node_id: str = "s1") -> Memory:
    return Memory(
        source=Neo4jNodeType.MEMORYSUMMARY,
        score=score,
        content=content,
        data={"id": node_id, "content": content},
        query="我出差通常坐什么车？",
        id=node_id,
    )


def _entity_item(name: str, *, score: float = 0.8, node_id: str = "e1") -> Memory:
    return Memory(
        source=Neo4jNodeType.EXTRACTEDENTITY,
        score=score,
        content=name,
        data={"id": node_id, "name": name},
        query="我出差通常坐什么车？",
        id=node_id,
    )


def _result(
    *memories: Memory, generated_summary: str | None = None
) -> MemorySearchResult:
    return MemorySearchResult(
        memories=list(memories),
        content_str="原始对话内容",
        generated_summary=generated_summary,
    )


class _FakeLLM:
    def __init__(self, *, result=None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.calls = 0

    async def ainvoke(self, messages, config=None):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._result


@pytest.mark.parametrize("mode", ["deep", "normal"])
def test_summary_wins_over_nodes_for_deep_and_normal(mode):
    result = _result(
        _summary_item("用户上次出差坐了高铁。"),
        _entity_item("杭州"),
        generated_summary=_TEXT,
    )
    assert build_retrieve_snapshot(
        result, "我出差通常坐什么车？", "zh", search_mode=mode
    ) == {
        "query": "我出差通常坐什么车？",
        "content": _TEXT,
    }


@pytest.mark.parametrize("mode", ["deep", "normal"])
def test_summary_creates_a_card_even_without_displayable_nodes(mode):
    result = _result(generated_summary=_TEXT)
    assert build_retrieve_snapshot(result, "q", "zh", search_mode=mode) == {
        "query": "q",
        "content": _TEXT,
    }


@pytest.mark.parametrize("mode", ["deep", "normal"])
def test_unusable_summary_falls_back_to_summary_and_entity_aggregation(mode):
    result = _result(
        _summary_item("用户上次出差坐了高铁。"),
        _entity_item("高铁", node_id="e-gt"),
        _entity_item("杭州", node_id="e-hz"),
        generated_summary="No relevant information found.",
    )
    assert build_retrieve_snapshot(result, "q", "zh", search_mode=mode) == {
        "query": "q",
        "content": "用户上次出差坐了高铁。\n相关内容：杭州。",
    }


def test_missing_summary_keeps_the_node_bodies():
    summary_only = _result(_summary_item("用户上次出差坐了高铁。"))
    assert build_retrieve_snapshot(summary_only, "q", "zh", search_mode="deep") == {
        "query": "q",
        "content": "用户上次出差坐了高铁。",
    }

    entity_only = _result(_entity_item("高铁", node_id="e-gt"))
    assert build_retrieve_snapshot(entity_only, "q", "zh", search_mode="normal") == {
        "query": "q",
        "content": "相关内容：高铁。",
    }


def test_empty_read_without_summary_makes_no_card():
    assert build_retrieve_snapshot(_result(), "q", "zh", search_mode="deep") is None


@pytest.mark.parametrize("mode", ["quick", "express"])
def test_non_target_modes_ignore_the_summary(mode):
    result = _result(_summary_item("用户上次出差坐了高铁。"), generated_summary=_TEXT)
    assert build_retrieve_snapshot(result, "q", "zh", search_mode=mode) == {
        "query": "q",
        "content": "用户上次出差坐了高铁。",
    }


def test_generated_summary_is_not_serialized():
    result = _result(generated_summary=_TEXT)
    assert "generated_summary" not in result.model_dump()
    assert "generated_summary" not in result.model_dump_json()


# ── Summary processor contract ─────────────────────────────────────


async def test_processor_keeps_the_answer_text_and_exposes_the_summary():
    # This prompt asks for plain text, so the extracted response is the summary.
    llm = _FakeLLM(result="用户短途出差通常坐高铁。")
    errors: list = []

    outcome = await RetrievalSummaryProcessor.summary(
        "我出差通常坐什么车？", "原始内容", "", llm, on_error=errors.append
    )

    assert outcome.answer_text == "用户短途出差通常坐高铁。"
    assert outcome.generated_summary == "用户短途出差通常坐高铁。"
    assert errors == []
    assert llm.calls == 1


async def test_processor_falls_back_to_raw_content_and_no_candidate_on_failure():
    llm = _FakeLLM(error=RuntimeError("model down"))
    errors: list = []

    outcome = await RetrievalSummaryProcessor.summary(
        "q", "原始内容", "", llm, on_error=errors.append
    )

    assert outcome.answer_text == "原始内容"
    assert outcome.generated_summary is None
    assert len(errors) == 1
    assert llm.calls == 1


@pytest.mark.parametrize("blank", ["", "   "])
async def test_processor_blank_summary_is_not_a_display_candidate(blank):
    llm = _FakeLLM(result=blank)

    outcome = await RetrievalSummaryProcessor.summary("q", "原始内容", "", llm)

    assert outcome.answer_text == blank
    assert outcome.generated_summary is None


async def test_unparseable_reply_reports_failure_once():
    llm = _FakeLLM(result={"summary": _TEXT})
    errors = []
    outcome = await RetrievalSummaryProcessor.summary(
        "q", "原文", "", llm, on_error=errors.append
    )
    assert outcome.answer_text == "原文"
    assert outcome.generated_summary is None
    assert len(errors) == llm.calls == 1


async def test_retry_preserves_card_identity_and_omits_content(monkeypatch, caplog):
    @asynccontextmanager
    async def db_context():
        yield object()

    monkeypatch.setattr(queue, "get_async_db_context", db_context)
    insert = AsyncMock(side_effect=RuntimeError(f"parameters: {_TEXT}"))
    monkeypatch.setattr(
        queue.MemoryDisplayRecordRepository, "bulk_insert_retrieved_async", insert
    )
    task = queue.RetrieveDisplayTask(
        id=uuid4(),
        operation_id=uuid4(),
        end_user_id=uuid4(),
        search_mode="normal",
        query="q",
        content=_TEXT,
        occurred_at=datetime.now(UTC),
    )
    await queue.MemoryRetrievalDisplayQueue()._write_batch([task])
    assert insert.await_count == 2
    for call in insert.await_args_list:
        assert call.args[1] == [task.to_row()]
    assert "RuntimeError" in caplog.text
    assert _TEXT not in caplog.text


@pytest.mark.parametrize("mode", ["deep", "normal"])
def test_mixed_summary_is_cleaned_before_snapshot_and_saved_in_full(mode):
    long_text = _TEXT * 90
    raw = f"{long_text}<user-info>隐私</user-info><entity><name>杭州</name></entity>"
    result = _result(generated_summary=raw)
    assert build_retrieve_snapshot(result, "q", "zh", search_mode=mode) == {
        "query": "q",
        "content": long_text + "\n杭州",
    }
    assert result.generated_summary == raw
