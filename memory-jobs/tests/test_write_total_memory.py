"""On-demand dashboard snapshots, isolated from the daily sweep and external services."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from src.celery_app import celery_app
from src.composition.memory_increment import build_write_total_memory_wiring
from src.domain.shared.clock import to_iso_z
from src.interfaces.tasks import registry
from src.models import MemoryIncrement

TASK = "memory_jobs.memory_increment.write_total"
WORKSPACE = uuid4()


@pytest.fixture
def snapshot(monkeypatch):
    engine = create_engine("sqlite://")
    MemoryIncrement.__table__.create(engine)
    sessions = sessionmaker(engine)
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE workspaces (id TEXT, storage_type TEXT)")
        db.exec_driver_sql(
            "CREATE TABLE end_users (id TEXT, workspace_id TEXT, "
            "is_active BOOLEAN, memory_count INT)"
        )
    runtime = Mock()
    runtime.postgres.session_factory.return_value = sessions
    use_case = build_write_total_memory_wiring(runtime, Mock())
    monkeypatch.setattr(
        registry, "_container", lambda: SimpleNamespace(write_total_memory=use_case)
    )

    def seed(storage, counts=()):
        users = [uuid4() for _ in counts]
        with engine.begin() as db:
            db.exec_driver_sql("INSERT INTO workspaces VALUES (?, ?)", (WORKSPACE.hex, storage))
            for uid, count in zip(users, counts, strict=True):
                db.exec_driver_sql(
                    "INSERT INTO end_users VALUES (?, ?, 1, ?)", (uid.hex, WORKSPACE.hex, count)
                )
            db.exec_driver_sql(
                "INSERT INTO end_users VALUES (?, ?, 0, 200), (?, ?, 1, 300)",
                (uuid4().hex, WORKSPACE.hex, uuid4().hex, uuid4().hex),
            )
        return [str(uid) for uid in users]

    yield SimpleNamespace(
        sessions=sessions,
        seed=seed,
        es=runtime.elasticsearch.client,
        task=celery_app.tasks[TASK],
    )
    engine.dispose()


def test_on_demand_only():
    assert celery_app.amqp.router.route({}, TASK)["queue"].name == "memory_jobs_tasks"
    assert all(entry["task"] != TASK for entry in celery_app.conf.beat_schedule.values())
    assert celery_app.conf.beat_schedule["write-all-workspaces-memory"]["task"] == (
        "memory_jobs.memory_increment.write_all_workspaces"
    )
    task = celery_app.tasks[TASK]
    assert not task.acks_late and not task.ignore_result and not task.autoretry_for
    assert (task.time_limit, task.soft_time_limit) == (3600, 3000)


def test_graph_counts_zero_memory_users_and_appends_each_request(snapshot):
    snapshot.seed("neo4j", [11, 0, 3])
    results = [snapshot.task.run(workspace_id=str(WORKSPACE)) for _ in range(2)]
    snapshot.es.assert_not_called()
    with snapshot.sessions() as db:
        rows = db.scalars(select(MemoryIncrement)).all()
        assert len(rows) == 2
        for result in results:
            row = db.get(MemoryIncrement, UUID(result["memory_increment_id"]))
            assert row.workspace_id == WORKSPACE and row.total_num == 14
            assert result == {
                "status": "SUCCESS",
                "workspace_id": str(WORKSPACE),
                "total_num": 14,
                "end_user_count": 3,
                "memory_increment_id": str(row.id),
                "created_at": to_iso_z(row.created_at),
                "elapsed_time": result["elapsed_time"],
            }


def test_rag_counts_undeleted_messages_only_for_active_users(snapshot):
    users = snapshot.seed(" RAG ", [88, 0, 1])
    search = snapshot.es.return_value.options.return_value.search
    buckets = [{"key": users[0], "doc_count": 6}, {"key": users[1], "doc_count": 2}]
    search.return_value = {"aggregations": {"by_user": {"buckets": buckets}}}
    result = snapshot.task.run(str(WORKSPACE))
    assert (result["total_num"], result["end_user_count"]) == (8, 2)
    query = search.call_args.kwargs
    assert query["index"] == "rag_memory_current"
    assert query["aggs"]["by_user"]["terms"] == {"field": "end_user_id", "size": 3}
    active, terms = query["query"]["bool"]["filter"]
    assert active == {"bool": {"must_not": [{"exists": {"field": "delete_at"}}]}}
    assert set(terms["terms"]["end_user_id"]) == set(users)
    with snapshot.sessions() as db:
        assert db.scalar(select(MemoryIncrement.total_num)) == 8


@pytest.mark.parametrize("storage", ["rag", "neo4j"])
def test_empty_workspace_appends_zero_without_es(snapshot, storage):
    snapshot.seed(storage)
    result = snapshot.task.run(str(WORKSPACE))
    assert (result["total_num"], result["end_user_count"]) == (0, 0)
    snapshot.es.assert_not_called()
    with snapshot.sessions() as db:
        assert db.scalar(select(MemoryIncrement.total_num)) == 0


@pytest.mark.parametrize("case", ["missing", "null_storage", "invalid_uuid", "es_error"])
def test_business_failure_is_a_result_without_a_snapshot(snapshot, case):
    workspace = "invalid" if case == "invalid_uuid" else str(WORKSPACE)
    if case == "null_storage":
        snapshot.seed(None)
    if case == "es_error":
        snapshot.seed("rag", [3])
        snapshot.es.return_value.options.return_value.search.side_effect = OSError("ES failed")
    result = snapshot.task.run(workspace_id=workspace)
    assert set(result) == {"status", "error", "workspace_id", "elapsed_time"}
    assert result["status"] == "FAILURE" and result["workspace_id"] == workspace
    if case in {"missing", "null_storage"}:
        assert result["error"] == f"workspace not found: {workspace}"
    if case == "es_error":
        assert result["error"] == "ES failed"
    with snapshot.sessions() as db:
        assert db.scalar(select(MemoryIncrement.id)) is None
