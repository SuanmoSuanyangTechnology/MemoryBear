"""memory-jobs fast write: the same emotion chain as the API.

The worker runs on blocking clients, so the checks here pin behaviour rather
than the event loop: which endpoint and wire format are used, which cache key is
consumed, what the LLM fallback is asked for, and what lands in Neo4j.
"""

import json
from pathlib import Path

import httpx
import pytest
from redbear_model.emotion.contracts import LEAF_TO_PRIMARY

URL = "https://models.example/model/proxy/predict"
MODEL = "hierarchical-emotion-classifier"
DECISION = {
    "primary_label": "conflict_repair",
    "secondary_label": "impatience",
    "primary_score": 0.85,
    "secondary_score": 0.92,
}


@pytest.fixture
def jobs(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "memory-jobs"))
    from src.infrastructure import fast_write_emotion

    return fast_write_emotion


class FakeRedis:
    """The two calls the classifier makes on a sync Redis client."""

    def __init__(self, entries=None):
        self.store = dict(entries or {})
        self.getdel_calls = []
        self.deleted = []

    def getdel(self, key):
        self.getdel_calls.append(key)
        return self.store.pop(key, None)

    def get(self, key):
        return self.store.get(key)

    def delete(self, key):
        self.deleted.append(key)
        self.store.pop(key, None)


def _install_transport(monkeypatch, jobs, handler):
    """Route the classifier's own AsyncClient through one mock transport."""
    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def factory(**kwargs):
        return real_client(transport=transport, timeout=kwargs.get("timeout"))

    monkeypatch.setattr(jobs.httpx, "AsyncClient", factory)


def _classifier(jobs, *, redis=None, timeout=1.0):
    return jobs.FastWriteEmotionClassifier(
        redis_provider=(lambda: redis) if redis is not None else None,
        url=URL,
        api_key="test-token",
        model=MODEL,
        timeout_seconds=timeout,
    )


def _decision(monkeypatch, jobs, body=None, status=200):
    hits = []
    body = {"final_decision": DECISION} if body is None else body

    def handler(request):
        hits.append(
            {
                "url": str(request.url),
                "model": request.headers.get("X-GPUStack-Model"),
                "auth": request.headers.get("Authorization"),
                "body": json.loads(request.content),
            }
        )
        return httpx.Response(status, json=body)

    _install_transport(monkeypatch, jobs, handler)
    return hits


def _fallback(leaf="anxiety", score=0.75, calls=None):
    calls = calls if calls is not None else []

    async def fallback(messages, schema):
        calls.append(messages)
        return schema(
            primary_label="emotional_support",
            secondary_label=leaf,
            primary_score=0.7,
            secondary_score=score,
        )

    return fallback, calls


def test_gpustack_request_carries_only_the_message(monkeypatch, jobs):
    hits = _decision(monkeypatch, jobs)

    result = _classifier(jobs).classify("怎么还没完成？")

    assert (result.emotion, result.emotion_score) == ("impatience", 0.92)
    assert hits == [
        {
            "url": URL,
            "model": MODEL,
            "auth": "Bearer test-token",
            "body": {"current_user_message": "怎么还没完成？"},
        }
    ]


def test_legacy_bert_payload_degrades_and_never_becomes_neutral(monkeypatch, jobs):
    _decision(monkeypatch, jobs, body={"top_emotion": "joy", "top_score": 0.9})

    assert _classifier(jobs).classify("怎么还没完成？") is None


def test_unconfigured_classifier_degrades(monkeypatch, jobs):
    hits = _decision(monkeypatch, jobs)
    classifier = jobs.FastWriteEmotionClassifier(
        redis_provider=None, url="", api_key="", model="", timeout_seconds=1.0
    )

    assert classifier.classify("怎么还没完成？") is None
    assert hits == []


def test_timeout_uses_the_llm_fallback(monkeypatch, jobs):
    def handler(request):
        raise httpx.ReadTimeout("GPUStack took too long", request=request)

    _install_transport(monkeypatch, jobs, handler)
    fallback, calls = _fallback()

    result = _classifier(jobs).classify("怎么还没完成？", fallback=fallback)

    assert (result.emotion, result.emotion_score) == ("anxiety", 0.75)
    assert [messages[-1] for messages in calls] == [("human", "怎么还没完成？")]


def test_service_error_uses_the_llm_fallback(monkeypatch, jobs):
    _decision(monkeypatch, jobs, body={"error": "boom"}, status=500)
    fallback, calls = _fallback()

    result = _classifier(jobs).classify("怎么还没完成？", fallback=fallback)

    assert result.emotion == "anxiety" and len(calls) == 1


def test_unknown_leaf_uses_the_llm_fallback(monkeypatch, jobs):
    _decision(
        monkeypatch,
        jobs,
        body={"final_decision": DECISION | {"secondary_label": "annoyance"}},
    )
    fallback, calls = _fallback()

    result = _classifier(jobs).classify("怎么还没完成？", fallback=fallback)

    assert result.emotion == "anxiety" and len(calls) == 1


def test_both_paths_down_degrade_to_none(monkeypatch, jobs):
    _decision(monkeypatch, jobs, body={"error": "boom"}, status=500)

    async def fallback(messages, schema):
        raise RuntimeError("no chat model")

    assert _classifier(jobs).classify("怎么还没完成？", fallback=fallback) is None


def test_real_neutral_is_kept_and_not_from_the_fallback(monkeypatch, jobs):
    _decision(
        monkeypatch,
        jobs,
        body={
            "final_decision": {
                "primary_label": "neutral",
                "secondary_label": "neutral",
                "primary_score": 0.55,
                "secondary_score": 0.55,
            }
        },
    )
    fallback, calls = _fallback()

    result = _classifier(jobs).classify("帮我总结一下", fallback=fallback)

    assert (result.emotion, result.emotion_score) == ("neutral", 0.55)
    assert calls == []


def test_reply_cache_entry_is_consumed_once_and_skips_the_service(monkeypatch, jobs):
    hits = _decision(monkeypatch, jobs)
    payload = json.dumps({"emotion": "impatience", "score": 0.92})
    redis = FakeRedis({f"fastwrite:emotion:v2:{MODEL}:mid-1": payload})
    classifier = _classifier(jobs, redis=redis)

    first = classifier.classify("怎么还没完成？", "mid-1")
    second = classifier.classify("怎么还没完成？", "mid-1")

    assert (first.emotion, first.emotion_score) == ("impatience", 0.92)
    # One read per call: the first hits, the second finds it already consumed.
    assert redis.getdel_calls == [f"fastwrite:emotion:v2:{MODEL}:mid-1"] * 2
    assert len(hits) == 1
    assert (second.emotion, second.emotion_score) == ("impatience", 0.92)


def test_unversioned_legacy_cache_entry_is_ignored(monkeypatch, jobs):
    hits = _decision(monkeypatch, jobs)
    payload = json.dumps({"emotion": "impatience", "score": 0.92})
    redis = FakeRedis({"fastwrite:emotion:mid-2": payload})

    result = _classifier(jobs, redis=redis).classify("怎么还没完成？", "mid-2")

    assert len(hits) == 1
    assert result.emotion == "impatience"


def test_corrupted_cache_entry_falls_back_to_the_service(monkeypatch, jobs):
    hits = _decision(monkeypatch, jobs)
    redis = FakeRedis({f"fastwrite:emotion:v2:{MODEL}:mid-3": "not-json"})

    result = _classifier(jobs, redis=redis).classify("怎么还没完成？", "mid-3")

    assert len(hits) == 1
    assert result.emotion == "impatience"


def test_total_budget_not_the_http_timeout_drives_the_deadline(jobs):
    """The 5 s HTTP timeout must not let GPUStack eat the shared budget."""
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class SlowHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            time.sleep(1.0)
            body = json.dumps({"final_decision": DECISION}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # silence the test's stderr
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    fallback, calls = _fallback()
    classifier = jobs.FastWriteEmotionClassifier(
        redis_provider=None,
        url=f"http://127.0.0.1:{server.server_address[1]}/predict",
        api_key="test-token",
        model=MODEL,
        timeout_seconds=5.0,
        total_timeout_seconds=0.4,
    )
    try:
        started = time.monotonic()
        result = classifier.classify("怎么还没完成？", fallback=fallback)
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()

    assert (result.emotion, result.emotion_score) == ("anxiety", 0.75)
    assert len(calls) == 1
    assert elapsed < 0.9, f"elapsed={elapsed:.3f}s"


def test_executor_wires_the_config_llm_as_the_fallback(monkeypatch, jobs):
    """GPUStack down -> the config's chat model answers with an EmotionDecision."""
    from redbear_model.emotion.contracts import EmotionDecision
    from src.application.ports.write.memory_config import MemoryConfigSettings
    from src.application.write.fast.native_fast_write import NativeFastWriteExecutor

    llm_id = "11111111-1111-1111-1111-111111111111"
    tenant_id = "22222222-2222-2222-2222-222222222222"
    config_id = "33333333-3333-3333-3333-333333333333"
    seen = {}

    class FakeModel:
        def call_structured(self, messages, schema, **kwargs):
            seen["messages"] = messages
            seen["schema"] = schema
            return schema(
                primary_label="positive_acknowledgment",
                secondary_label="realization",
                primary_score=0.8,
                secondary_score=0.9,
            )

    class FakeChatModels:
        def chat_model(self, model_id, tenant, timeout_seconds=None):
            seen["target"] = (str(model_id), str(tenant), timeout_seconds)
            return FakeModel()

    class Slots:
        llm = llm_id
        embedding = None

    class Reader:
        def workspace_models(self, config_id):
            return Slots()

        def settings(self, config_id):
            return MemoryConfigSettings(emotion_enabled=True)

    def handler(request):
        raise httpx.ConnectError("GPUStack is down", request=request)

    _install_transport(monkeypatch, jobs, handler)
    classifier = _classifier(jobs)
    executor = NativeFastWriteExecutor(
        dialogue_writer=None,
        emotion=classifier,
        chat_models=FakeChatModels(),
        config_reader=Reader(),
        emotion_total_timeout_seconds=3.0,
    )

    fallback = executor._emotion_fallback(config_id, tenant_id)
    result = classifier.classify("我终于理解了", fallback=fallback)

    assert (result.emotion, result.emotion_score) == ("realization", 0.9)
    assert seen["schema"] is EmotionDecision
    assert seen["messages"][-1] == ("human", "我终于理解了")
    assert seen["target"] == (llm_id, tenant_id, 3.0)


def test_executor_leaves_the_fallback_off_without_chat_models(jobs):
    from src.application.write.fast.native_fast_write import NativeFastWriteExecutor

    executor = NativeFastWriteExecutor(dialogue_writer=None, emotion=None)

    assert executor._emotion_fallback("33333333-3333-3333-3333-333333333333", "t") is None


def test_leaf_vocabulary_matches_the_api(monkeypatch, jobs):
    from src.domain.shared import emotion_vocabulary as jobs_vocabulary

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "api"))
    from app.core.memory.emotion import emotion_buckets as api_vocabulary

    assert set(jobs_vocabulary.EMOTION_LEXICON) == set(LEAF_TO_PRIMARY)
    assert dict(jobs_vocabulary.EMOTION_LEXICON) == dict(api_vocabulary.EMOTION_LEXICON)


def test_statement_inheritance_keeps_a_leaf_code(jobs):
    from src.domain.write_emotion import (
        build_inherited_emotion,
        build_statement_emotion_fields,
    )

    inherited = build_inherited_emotion("impatience", "0.9")

    assert (inherited.emotion_type, inherited.emotion_intensity) == ("impatience", 0.9)
    fields = build_statement_emotion_fields("等太久了，快点", inherited)
    assert fields["emotion_type"] == "impatience"
    assert fields["emotion_keywords"] == ["等太久", "快点"]
    assert build_inherited_emotion("fear", None).emotion_type == "anxiety"
    assert build_inherited_emotion("nostalgia", 0.5) is None


def test_dialogue_write_matches_the_api_emotion_semantics(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "memory-jobs"))
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "api"))
    from app.core.memory.storage.provider.neo4j.graph_write_queries import (
        DIALOGUE_NODE_SAVE as API_QUERY,
    )
    from src.infrastructure.persistence.neo4j.dialogue_write_queries import (
        DIALOGUE_NODE_SAVE as JOBS_QUERY,
    )

    first_write_wins = "(n.emotion IS NULL OR n.emotion_score IS NULL)"
    for query in (JOBS_QUERY, API_QUERY):
        assert first_write_wins in query
        assert "size(canWrite) > 0 OR n.emotion IS NULL" not in query
        assert "prev_emotion" in query and "prev_emotion_score" in query


def test_backfill_predicate_treats_a_missing_score_as_no_emotion(jobs):
    from src.application.write.fast.fast_write import should_backfill_on_fast_side

    assert should_backfill_on_fast_side("normal", None, None, "impatience", 0.9)
    # API parity: a node carrying only one half of the pair still counts as empty.
    assert should_backfill_on_fast_side("normal", "impatience", None, "anger", 0.8)
    # A node that already has both keeps its committed decision.
    assert not should_backfill_on_fast_side("normal", "anger", 0.7, "impatience", 0.9)
    assert not should_backfill_on_fast_side("fast", None, None, "impatience", 0.9)
    assert not should_backfill_on_fast_side("normal", None, None, None, None)


def test_fast_side_backfill_skips_unclassified_and_absent_state(jobs):
    from datetime import UTC, datetime

    from src.application.write.fast.fast_write import (
        FastWriteMemoryUseCase,
        FastWriteRequest,
    )

    calls = []

    def backfill(end_user_id, dialogue_id, emotion, score):
        calls.append((end_user_id, dialogue_id, emotion, score))
        return 1

    use_case = FastWriteMemoryUseCase(
        embed=lambda text: None, write=lambda dialogue: None, backfill_emotions=backfill
    )
    request = FastWriteRequest(
        end_user_id="u1",
        config_id="c1",
        workspace_id="w1",
        content="等太久了",
        message_seq=1,
        source="chat",
        language="zh",
        created_at=datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None),
    )
    dialogue = {"id": "Dialog_1"}

    assert use_case._backfill(request, dialogue, None, "impatience", 0.9) == 0
    assert use_case._backfill(request, dialogue, {"write_mode": "fast"}, "impatience", 0.9) == 0
    assert calls == []

    assert use_case._backfill(request, dialogue, {"write_mode": "normal"}, "impatience", 0.9) == 1
    assert calls == [("u1", "Dialog_1", "impatience", 0.9)]

    calls.clear()
    assert use_case._backfill(
        request,
        dialogue,
        {"write_mode": "normal", "emotion": "anger", "emotion_score": None},
        "impatience",
        0.9,
    ) == 1
    assert calls == [("u1", "Dialog_1", "impatience", 0.9)]

    calls.clear()
    assert use_case._backfill(
        request,
        dialogue,
        {"write_mode": "normal", "emotion": "anger", "emotion_score": 0.7},
        "impatience",
        0.9,
    ) == 0
    assert calls == []


class _FakeResult:
    def __init__(self, rows=None):
        self._rows = rows or []

    def data(self):
        return self._rows

    def consume(self):
        return None


class _FakeTx:
    def __init__(self, saved_rows=None, candidate_rows=None):
        self.calls = []
        self._saved_rows = saved_rows
        self._candidate_rows = candidate_rows or [{"id": "s1", "statement": "等太久了，快点"}]

    def run(self, query, **params):
        self.calls.append((query, params))
        if params.get("rows") is not None:
            if self._saved_rows is not None:
                return _FakeResult(self._saved_rows)
            return _FakeResult([{"id": row["id"]} for row in params["rows"]])
        return _FakeResult(self._candidate_rows)


class _FakeSession:
    def __init__(self, tx):
        self._tx = tx

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute_write(self, fn):
        return fn(self._tx)


class _FakeClient:
    def __init__(self, tx):
        self._tx = tx

    def session(self):
        return _FakeSession(self._tx)


def _backfill_adapter(jobs, tx, emitted):
    from src.infrastructure.persistence.neo4j.statement_emotion_backfill import (
        Neo4jStatementEmotionBackfill,
    )

    return Neo4jStatementEmotionBackfill(
        lambda: _FakeClient(tx), emit_upsert=emitted.append
    )


def test_backfill_emits_only_actually_updated_statement_ids(jobs):
    from src.infrastructure.persistence.neo4j.statement_emotion_backfill import (
        CANDIDATES_CYPHER,
        SAVE_CYPHER,
    )

    tx = _FakeTx(saved_rows=[{"id": "s1"}, {"id": None}])
    emitted = []
    adapter = _backfill_adapter(jobs, tx, emitted)

    assert adapter.backfill(
        end_user_id="u1",
        dialogue_id="Dialog_1",
        emotion="impatience",
        emotion_score=0.9,
    ) == 1

    assert tx.calls[0][0] is CANDIDATES_CYPHER
    assert set(tx.calls[0][1]) == {"dialogue_id", "end_user_id"}
    _save_query, save_params = tx.calls[1]
    assert _save_query is SAVE_CYPHER
    assert set(save_params) == {"rows", "end_user_id"}
    assert save_params["rows"][0]["emotion_type"] == "impatience"
    assert "event_id" not in save_params["rows"][0]
    assert emitted == [["s1"]]
    assert len(tx.calls) == 2


@pytest.mark.parametrize(
    ("saved_ids", "expected"),
    [(["s2"], ["s2"]), ([], []), (["s2", "s2", None, "", "s1"], ["s2", "s1"])],
)
def test_backfill_only_emits_unique_saved_ids(jobs, saved_ids, expected):
    tx = _FakeTx(
        candidate_rows=[{"id": "s1", "statement": "先说的"}, {"id": "s2", "statement": "后说的"}],
        saved_rows=[{"id": sid} for sid in saved_ids],
    )
    emitted = []
    adapter = _backfill_adapter(jobs, tx, emitted)
    assert adapter.backfill(
        end_user_id="u1", dialogue_id="Dialog_1", emotion="impatience", emotion_score=0.9
    ) == len(expected)
    assert [row["id"] for row in tx.calls[1][1]["rows"]] == ["s1", "s2"]
    assert emitted == ([expected] if expected else [])


@pytest.mark.parametrize("wrapped", [False, True])
def test_failed_outbox_publish_reports_zero(jobs, caplog, wrapped):
    from src.application.ports.outbox.outbox_write import OutboxEnqueueError
    from src.infrastructure.persistence.neo4j.statement_emotion_backfill import (
        Neo4jStatementEmotionBackfill,
    )

    tx = _FakeTx(saved_rows=[{"id": "s1"}, {"id": "s1"}])

    def emit(_statement_ids):
        if wrapped:
            raise OutboxEnqueueError([], "RuntimeError")
        error = RuntimeError("private-sql-params")
        error.reason = "private-sql-params"
        raise error

    adapter = Neo4jStatementEmotionBackfill(lambda: _FakeClient(tx), emit_upsert=emit)

    assert adapter.backfill(
        end_user_id="u1", dialogue_id="Dialog_1", emotion="impatience", emotion_score=0.9
    ) == 0
    assert len(tx.calls) == 2
    assert "dialogue_id=Dialog_1" in caplog.text and "end_user_id=u1" in caplog.text
    assert "neo4j_updated=1" in caplog.text and "error=RuntimeError" in caplog.text
    assert "private-sql-params" not in caplog.text


def test_backfill_failure_degrades_without_raising(jobs, caplog):
    from src.infrastructure.persistence.neo4j.statement_emotion_backfill import (
        Neo4jStatementEmotionBackfill,
    )

    tx = _FakeTx()

    class FailingSession:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute_write(self, fn):
            raise RuntimeError("neo4j is down")

    class FailingClient:
        def session(self):
            return FailingSession()

    emitted = []
    adapter = Neo4jStatementEmotionBackfill(
        lambda: FailingClient(), emit_upsert=emitted.append
    )

    assert adapter.backfill(
        end_user_id="u1", dialogue_id="Dialog_1", emotion="impatience", emotion_score=0.9
    ) == 0
    assert emitted == []
    assert tx.calls == []
    assert "dialogue_id=Dialog_1" in caplog.text and "end_user_id=u1" in caplog.text
    assert "error=RuntimeError" in caplog.text and "neo4j is down" not in caplog.text


def test_backfill_queries_match_the_api(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "memory-jobs"))
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "api"))
    from app.repositories.neo4j import cypher_queries as api_queries
    from src.infrastructure.persistence.neo4j import statement_emotion_backfill as jobs

    for api_query, jobs_query in (
        (api_queries.STATEMENT_EMOTION_BACKFILL_CANDIDATES, jobs.CANDIDATES_CYPHER),
        (api_queries.STATEMENT_EMOTION_BACKFILL_SAVE, jobs.SAVE_CYPHER),
    ):
        normalize = lambda text: " ".join(text.split())
        assert normalize(api_query) == normalize(jobs_query)
        assert "_emotion_backfill_event_id" not in api_query
        assert "project_only" not in api_query
    assert not hasattr(jobs, "PROJECTED_CYPHER")
