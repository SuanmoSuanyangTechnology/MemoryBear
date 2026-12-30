"""Statement-shape tests for the paged re-embed fan-out repository methods."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy.dialects import postgresql

from src.infrastructure.persistence.postgres.reembed_repository import (
    PostgresReembedJobStore,
)


class _Result:
    def __init__(self, rows=(), rowcount=0):
        self._rows = list(rows)
        self.rowcount = rowcount

    def all(self):
        return list(self._rows)

    def one(self):
        return self._rows[0]

    def first(self):
        return self._rows[0] if self._rows else None

    def scalars(self):
        return self


class _Session:
    def __init__(self, result):
        self.result = result
        self.statements = []

    def execute(self, statement):
        self.statements.append(statement)
        return self.result


class _Transaction:
    def __init__(self, session):
        self.session = session

    def __enter__(self):
        return self.session

    def __exit__(self, *exc_info):
        return False


class _Sessions:
    def __init__(self, result):
        self.session = _Session(result)

    def begin(self):
        return _Transaction(self.session)


def _compiled(statement):
    return statement.compile(dialect=postgresql.dialect())


def test_active_end_user_page_uses_keyset_cursor_and_limit():
    first_id = uuid.uuid4()
    cursor_id = uuid.uuid4()
    sessions = _Sessions(_Result([(first_id,)]))
    store = PostgresReembedJobStore(sessions)

    page = store.active_end_user_page(
        uuid.uuid4(), after_end_user_id=str(cursor_id), limit=2
    )

    assert page == [str(first_id)]
    compiled = _compiled(sessions.session.statements[0])
    sql = str(compiled)
    assert "FROM end_users" in sql
    assert "end_users.is_active IS true" in sql
    assert "end_users.id >" in sql
    assert "ORDER BY end_users.id ASC" in sql
    assert "LIMIT" in sql
    assert cursor_id in compiled.params.values()
    assert 2 in compiled.params.values()


def test_active_end_user_page_without_cursor_has_no_keyset_predicate():
    sessions = _Sessions(_Result([]))
    store = PostgresReembedJobStore(sessions)

    assert store.active_end_user_page(
        uuid.uuid4(), after_end_user_id=None, limit=5
    ) == []

    sql = str(_compiled(sessions.session.statements[0]))
    assert "end_users.id >" not in sql
    assert "ORDER BY end_users.id ASC" in sql


def test_active_end_user_page_rejects_invalid_cursor_and_nonpositive_limit():
    sessions = _Sessions(_Result([]))
    store = PostgresReembedJobStore(sessions)
    workspace_id = uuid.uuid4()

    with pytest.raises(ValueError, match="pagination cursor"):
        store.active_end_user_page(
            workspace_id, after_end_user_id="not-a-uuid", limit=5
        )
    assert store.active_end_user_page(
        workspace_id, after_end_user_id=None, limit=0
    ) == []
    assert sessions.session.statements == []


def test_claimable_end_users_page_uses_end_user_id_keyset_and_limit():
    sessions = _Sessions(_Result([("u-cursor-next",)]))
    store = PostgresReembedJobStore(sessions)
    job_id = str(uuid.uuid4())
    stale_before = datetime(2026, 1, 1)

    page = store.claimable_end_users_page(
        job_id,
        max_attempts=3,
        stale_before=stale_before,
        after_end_user_id="u-cursor",
        limit=2,
    )

    assert page == ["u-cursor-next"]
    compiled = _compiled(sessions.session.statements[0])
    sql = str(compiled)
    assert "memory_reembed_job_users.end_user_id >" in sql
    assert "ORDER BY memory_reembed_job_users.end_user_id ASC" in sql
    assert "LIMIT" in sql
    assert "u-cursor" in compiled.params.values()
    assert 2 in compiled.params.values()
    assert "created_at" not in sql.split("ORDER BY")[1]


def test_claimable_end_users_page_without_cursor_and_nonpositive_limit():
    sessions = _Sessions(_Result([]))
    store = PostgresReembedJobStore(sessions)
    job_id = str(uuid.uuid4())
    stale_before = datetime(2026, 1, 1) - timedelta(minutes=5)

    assert store.claimable_end_users_page(
        job_id,
        max_attempts=3,
        stale_before=stale_before,
        after_end_user_id=None,
        limit=0,
    ) == []
    assert sessions.session.statements == []

    assert store.claimable_end_users_page(
        job_id,
        max_attempts=3,
        stale_before=stale_before,
        after_end_user_id=None,
        limit=5,
    ) == []
    sql = str(_compiled(sessions.session.statements[0]))
    assert "memory_reembed_job_users.end_user_id >" not in sql
    assert "ORDER BY memory_reembed_job_users.end_user_id ASC" in sql


def test_start_job_running_only_updates_job_and_reports_transition():
    sessions = _Sessions(_Result(rowcount=1))
    store = PostgresReembedJobStore(sessions)

    assert store.start_job_running(str(uuid.uuid4())) is True
    sql = str(_compiled(sessions.session.statements[0]))
    assert sql.startswith("UPDATE memory_reembed_jobs")
    assert "FROM end_users" not in sql
    assert "memory_reembed_jobs.status IN" in sql
    assert "coalesce(memory_reembed_jobs.started_at" in sql
    assert len(sessions.session.statements) == 1

    sessions.session.result = _Result(rowcount=0)
    assert store.start_job_running(str(uuid.uuid4())) is False


def test_ensure_job_users_batches_inserts_without_refreshing_counters():
    sessions = _Sessions(_Result(rowcount=5))
    store = PostgresReembedJobStore(sessions)
    node_counts = {f"user-{index}": index + 1 for index in range(1200)}

    inserted = store.ensure_job_users(str(uuid.uuid4()), node_counts)

    assert inserted == 10  # two batches, fake rowcount 5 each
    assert len(sessions.session.statements) == 2
    for statement in sessions.session.statements:
        compiled = _compiled(statement)
        sql = str(compiled)
        assert sql.startswith("INSERT INTO memory_reembed_job_users")
        assert "ON CONFLICT (job_id, end_user_id) DO NOTHING" in sql
        assert len(compiled.params) <= 65535
    assert len(_compiled(sessions.session.statements[0]).params) > len(
        _compiled(sessions.session.statements[1]).params
    )
    assert all(
        "memory_reembed_jobs" not in str(_compiled(statement))
        for statement in sessions.session.statements
    )


def test_ensure_job_users_with_empty_page_executes_nothing():
    sessions = _Sessions(_Result(rowcount=0))
    store = PostgresReembedJobStore(sessions)

    assert store.ensure_job_users(str(uuid.uuid4()), {}) == 0
    assert sessions.session.statements == []
