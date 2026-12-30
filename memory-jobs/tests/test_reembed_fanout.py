"""Fan-out streaming tests for the memory-jobs re-embed driver.

These pin the bounded-memory page pipeline: active end_users are inventoried
and written one page at a time, job counters are refreshed once, and dispatch
walks claimable users page by page.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest

import src.application.reembed.service as service_module
from src.application.ports.reembed import ReembedJobSnapshot
from src.application.reembed.service import ReembedService


class FakeEmbedder:
    def embed_documents(self, texts):
        return [[0.1] * 768 for _ in texts]


class FakeEmbedderFactory:
    def embedding_model(self, config_id, tenant_id):
        return FakeEmbedder()


class FakeAlerts:
    def report_failure(self, **kwargs):
        return True

    def report_completion(self, **kwargs):
        return True


class FakeState:
    def __init__(self):
        self.heartbeats = 0
        self.clears = 0
        self.released = []

    def claim_job(self, job_id, owner):
        return owner

    def release_job_claim(self, job_id, owner):
        self.released.append((job_id, owner))
        return True

    def touch_job_heartbeat(self, job_id):
        self.heartbeats += 1

    def clear_job_heartbeat(self, job_id):
        self.clears += 1


class FakeJobStore:
    def __init__(
        self,
        *,
        job_id,
        active_ids,
        claimable_ids,
        start_result,
        storage_type,
    ):
        self.job_id = job_id
        self.active_ids = list(active_ids)
        self.claimable_ids = list(claimable_ids)
        self.start_result = start_result
        self._snapshot = ReembedJobSnapshot(
            id=job_id,
            workspace_id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            status="pending",
            new_embedding_config_id=str(uuid.uuid4()),
            old_model_name="old-model",
            new_model_name="new-model",
            created_at=datetime(2026, 1, 1),
            started_at=None,
            finished_at=None,
            total_end_users=0,
            total_nodes=0,
            processed_nodes=0,
            failed_nodes=0,
            error=None,
            storage_type=storage_type,
        )
        self.active_page_calls = []
        self.claimable_page_calls = []
        self.ensure_calls = []
        self.refresh_calls = 0
        self.refresh_result = {}
        self.fail_stale_calls = 0
        self.finalize_calls = []
        self.events = []

    def snapshot(self, job_id):
        return self._snapshot

    def workspace_targets_model(self, workspace_id, target_config_id):
        return True

    def newer_active_job_exists(self, workspace_id, created_at, job_id):
        return False

    def start_job_running(self, job_id):
        self.events.append("start")
        return self.start_result

    def active_end_user_page(self, workspace_id, *, after_end_user_id, limit):
        self.events.append("active_page")
        self.active_page_calls.append((after_end_user_id, limit))
        start = 0
        if after_end_user_id is not None:
            start = self.active_ids.index(after_end_user_id) + 1
        return self.active_ids[start : start + limit]

    def ensure_job_users(self, job_id, node_counts):
        self.events.append("ensure")
        self.ensure_calls.append(dict(node_counts))
        return len(node_counts)

    def refresh_job_counters(self, job_id):
        self.events.append("refresh_counters")
        self.refresh_calls += 1
        return self.refresh_result

    def fail_stale_job_users(self, job_id, *, stale_before):
        self.events.append("fail_stale")
        self.fail_stale_calls += 1
        return 0

    def claimable_end_users_page(
        self,
        job_id,
        *,
        max_attempts,
        stale_before,
        after_end_user_id,
        limit,
    ):
        self.events.append("claimable_page")
        self.claimable_page_calls.append((after_end_user_id, limit))
        start = 0
        if after_end_user_id is not None:
            start = self.claimable_ids.index(after_end_user_id) + 1
        return self.claimable_ids[start : start + limit]

    def finalize_job_if_complete(
        self, job_id, *, allow_empty=False, max_attempts, stale_before
    ):
        self.events.append("finalize")
        self.finalize_calls.append({"allow_empty": allow_empty})
        return None


class FakeInventory:
    def __init__(self, counts, *, fail_on_call=None):
        self.counts = dict(counts)
        self.fail_on_call = fail_on_call
        self.pages = []

    def inventory_end_users(self, end_user_ids):
        self.pages.append(list(end_user_ids))
        if self.fail_on_call is not None and len(self.pages) == self.fail_on_call:
            raise RuntimeError("inventory backend unavailable")
        return {user_id: self.counts.get(user_id, 0) for user_id in end_user_ids}


class FakePublisher:
    def __init__(self, failing=()):
        self.failing = set(failing)
        self.published = []

    def publish_reembed_end_user(self, *, job_id, end_user_id):
        self.published.append((job_id, end_user_id))
        return None if end_user_id in self.failing else "task-id"

    def publish_reembed_job(self, *, job_id):
        return "task-id"


class FakeDegradeCache:
    def invalidate(self, end_user_id):
        pass


def _build_service(
    monkeypatch,
    *,
    active_ids,
    counts,
    claimable_ids=None,
    start_result=True,
    failing=(),
    storage_type="graph",
    fail_inventory_on_call=None,
):
    monkeypatch.setattr(service_module, "REEMBED_FANOUT_PAGE_SIZE", 2)
    job_id = str(uuid.uuid4())
    jobs = FakeJobStore(
        job_id=job_id,
        active_ids=active_ids,
        claimable_ids=claimable_ids or [],
        start_result=start_result,
        storage_type=storage_type,
    )
    state = FakeState()
    nodes = FakeInventory(counts, fail_on_call=fail_inventory_on_call)
    rag = FakeInventory(counts, fail_on_call=fail_inventory_on_call)
    publisher = FakePublisher(failing)
    service = ReembedService(
        job_store=jobs,
        state=state,
        degrade_cache=FakeDegradeCache(),
        embedder_factory=FakeEmbedderFactory(),
        node_store=nodes,
        rag_store=rag,
        alerts=FakeAlerts(),
        publisher=publisher,
        embedding_batch_size=16,
    )
    return service, job_id, jobs, state, nodes, rag, publisher


def test_fanout_streams_inventory_and_dispatch_in_pages(monkeypatch):
    active = [f"u0{i}" for i in range(1, 6)]
    counts = {
        active[0]: 3,
        active[1]: 0,
        active[2]: 2,
        active[3]: 5,
        active[4]: 0,
    }
    claimable = [active[0], active[2], active[3], active[4]]
    service, job_id, jobs, state, nodes, rag, publisher = _build_service(
        monkeypatch,
        active_ids=active,
        counts=counts,
        claimable_ids=claimable,
    )

    result = service.run_job(job_id, "owner-1")

    assert result.values["status"] == "DISPATCHED"
    assert result.values["total_end_users"] == 3
    assert result.values["dispatched"] == 4
    assert jobs.active_page_calls == [
        (None, 2),
        (active[1], 2),
        (active[3], 2),
    ]
    assert nodes.pages == [
        [active[0], active[1]],
        [active[2], active[3]],
        [active[4]],
    ]
    assert rag.pages == []
    assert jobs.ensure_calls == [
        {active[0]: 3},
        {active[2]: 2, active[3]: 5},
    ]
    assert jobs.refresh_calls == 1
    assert jobs.fail_stale_calls == 1
    assert jobs.claimable_page_calls == [
        (None, 2),
        (active[2], 2),
        (active[4], 2),
    ]
    assert [user_id for _, user_id in publisher.published] == claimable
    assert state.clears == 0
    assert state.released == [(job_id, "owner-1")]
    ensure_positions = [
        index for index, event in enumerate(jobs.events) if event == "ensure"
    ]
    refresh_position = jobs.events.index("refresh_counters")
    assert refresh_position > max(ensure_positions)
    assert refresh_position < jobs.events.index("claimable_page")


def test_fanout_uses_rag_inventory_for_rag_workspaces(monkeypatch):
    active = ["r1", "r2"]
    counts = {"r1": 1, "r2": 4}
    service, job_id, jobs, _state, nodes, rag, _publisher = _build_service(
        monkeypatch,
        active_ids=active,
        counts=counts,
        claimable_ids=active,
        storage_type="rag",
    )

    result = service.run_job(job_id, "owner-1")

    assert result.values["status"] == "DISPATCHED"
    assert result.values["total_end_users"] == 2
    assert rag.pages == [active]
    assert nodes.pages == []
    assert jobs.ensure_calls == [{"r1": 1, "r2": 4}]


def test_fanout_without_nodes_across_pages_is_nothing_to_do(monkeypatch):
    active = ["n1", "n2", "n3"]
    service, job_id, jobs, state, nodes, _rag, publisher = _build_service(
        monkeypatch,
        active_ids=active,
        counts={},
        claimable_ids=active,
    )

    result = service.run_job(job_id, "owner-1")

    assert result.values["status"] == "NOTHING_TO_DO"
    assert result.values["total_end_users"] == 0
    assert result.values["dispatched"] == 0
    assert nodes.pages == [["n1", "n2"], ["n3"]]
    assert jobs.ensure_calls == []
    assert jobs.refresh_calls == 1
    assert jobs.finalize_calls == [{"allow_empty": True}]
    assert jobs.claimable_page_calls == []
    assert publisher.published == []
    assert state.clears >= 1
    assert state.released == [(job_id, "owner-1")]


def test_fanout_without_nodes_still_dispatches_existing_claimable_rows(monkeypatch):
    existing = ["old1", "old2"]
    service, job_id, jobs, state, nodes, _rag, publisher = _build_service(
        monkeypatch,
        active_ids=[],
        counts={},
        claimable_ids=existing,
    )
    jobs.refresh_result = {"total_end_users": len(existing)}

    result = service.run_job(job_id, "owner-1")

    assert result.values["status"] == "DISPATCHED"
    assert result.values["total_end_users"] == 2
    assert result.values["dispatched"] == 2
    assert nodes.pages == []
    assert jobs.ensure_calls == []
    assert jobs.refresh_calls == 1
    assert jobs.finalize_calls == []
    assert [user_id for _, user_id in publisher.published] == existing
    assert state.clears == 0
    assert state.released == [(job_id, "owner-1")]


def test_fanout_dispatch_failure_clears_heartbeat_and_continues(monkeypatch):
    active = ["p1", "p2", "p3"]
    counts = {"p1": 1, "p2": 2, "p3": 3}
    service, job_id, _jobs, state, _nodes, _rag, publisher = _build_service(
        monkeypatch,
        active_ids=active,
        counts=counts,
        claimable_ids=active,
        failing={"p2"},
    )

    result = service.run_job(job_id, "owner-1")

    assert result.values["status"] == "DISPATCHED"
    assert result.values["dispatched"] == 3
    assert [user_id for _, user_id in publisher.published] == active
    assert state.clears >= 1
    assert state.released == [(job_id, "owner-1")]


def test_fanout_skips_all_reads_when_job_is_no_longer_active(monkeypatch):
    active = ["x1", "x2"]
    service, job_id, jobs, state, nodes, _rag, publisher = _build_service(
        monkeypatch,
        active_ids=active,
        counts={"x1": 1},
        claimable_ids=active,
        start_result=False,
    )

    result = service.run_job(job_id, "owner-1")

    assert result.values["status"] == "SKIPPED"
    assert result.values["reason"] == "job_not_active"
    assert jobs.active_page_calls == []
    assert nodes.pages == []
    assert jobs.ensure_calls == []
    assert jobs.claimable_page_calls == []
    assert jobs.refresh_calls == 0
    assert jobs.finalize_calls == []
    assert publisher.published == []
    assert state.clears >= 1
    assert state.released == [(job_id, "owner-1")]


def test_fanout_inventory_failure_clears_heartbeat_and_releases_claim(monkeypatch):
    active = ["f1", "f2", "f3"]
    service, job_id, jobs, state, _nodes, _rag, publisher = _build_service(
        monkeypatch,
        active_ids=active,
        counts={"f1": 1, "f2": 2, "f3": 3},
        claimable_ids=active,
        fail_inventory_on_call=2,
    )

    with pytest.raises(RuntimeError, match="inventory backend unavailable"):
        service.run_job(job_id, "owner-1")

    assert jobs.ensure_calls == [{"f1": 1, "f2": 2}]
    assert jobs.refresh_calls == 0
    assert publisher.published == []
    assert state.clears >= 1
    assert state.released == [(job_id, "owner-1")]
