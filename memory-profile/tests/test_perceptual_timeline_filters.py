"""Perceptual timeline filter contract: route params, service normalization, SQL."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from src.common.errors import BizCode, LocalizedProfileError
from src.error_handlers import register_error_handlers
from src.i18n import LanguageMiddleware, configure_i18n
from src.middleware.auth import MemoryPrincipal
from src.middleware.identity import require_memory_context
from src.modules.perceptual import routes as perceptual
from src.modules.perceptual.handler import PerceptualMemoryHandler
from src.repositories.perceptual import MemoryPerceptualRepository
from src.services.perceptual import PerceptualMemoryService


@pytest.fixture(autouse=True)
def _i18n():
    configure_i18n()


@pytest.fixture
def client():
    app = FastAPI()
    app.add_middleware(LanguageMiddleware)
    register_error_handlers(app)
    principal = MemoryPrincipal(
        actor_id=uuid4(),
        tenant_id=uuid4(),
        workspace_id=uuid4(),
        source="in_api",
        actor_kind="actor",
        trace_id="test",
    )
    service = SimpleNamespace(
        timeline=AsyncMock(
            return_value={
                "page": {
                    "page": 1,
                    "pagesize": 10,
                    "total": 0,
                    "hasnext": False,
                },
                "items": [],
            }
        )
    )
    app.dependency_overrides[require_memory_context] = lambda: principal
    app.dependency_overrides[perceptual._USER_MEMORY.dependency] = lambda: None
    app.state.runtime = SimpleNamespace()
    app.include_router(perceptual.router, prefix="/internal/v1")
    return TestClient(app), service


def _patch_handler(monkeypatch, service):
    monkeypatch.setattr(
        perceptual,
        "_handler",
        lambda _: PerceptualMemoryHandler(service=service),
    )


def test_timeline_forwards_filters(client, monkeypatch):
    test_client, service = client
    _patch_handler(monkeypatch, service)
    end_user_id = str(uuid4())

    response = test_client.get(
        f"/internal/v1/memory/perceptual/{end_user_id}/timeline",
        params={
            "perceptual_type": 1,
            "page": 2,
            "pagesize": 20,
            "start_time": 1767225600000,
            "end_time": 1767312000000,
            "keyword": " test.mp4 ",
        },
    )

    assert response.status_code == 200
    kwargs = service.timeline.await_args.kwargs
    assert kwargs["perceptual_type"] == 1
    assert kwargs["page"] == 2
    assert kwargs["pagesize"] == 20
    assert kwargs["start_time"] == 1767225600000
    assert kwargs["end_time"] == 1767312000000
    assert kwargs["keyword"] == " test.mp4 "


def test_timeline_rejects_inverted_time_window(client, monkeypatch):
    test_client, service = client
    _patch_handler(monkeypatch, service)

    response = test_client.get(
        f"/internal/v1/memory/perceptual/{uuid4()}/timeline",
        params={"start_time": 2000, "end_time": 1000},
        headers={"Accept-Language": "en"},
    )

    assert response.status_code == 400
    body = response.json()
    assert body["code"] == 1003
    assert body["msg"] == "start_time must not be greater than end_time"
    service.timeline.assert_not_awaited()


async def test_service_normalizes_keyword_and_inclusive_window():
    repository = SimpleNamespace(timeline=AsyncMock(return_value=([], 0)))
    service = PerceptualMemoryService(repository=repository)

    await service.timeline(
        end_user_id=uuid4(),
        workspace_id=uuid4(),
        perceptual_type=None,
        page=1,
        pagesize=10,
        start_time=1767225600000,
        end_time=1767225600000,
        keyword="  report  ",
    )

    kwargs = repository.timeline.await_args.kwargs
    assert kwargs["keyword"] == "report"
    assert kwargs["start_at"] == datetime(2026, 1, 1, 0, 0, 0)
    assert kwargs["end_at_exclusive"] == datetime(2026, 1, 1, 0, 0, 0, 1000)


async def test_service_treats_blank_keyword_as_omitted():
    repository = SimpleNamespace(timeline=AsyncMock(return_value=([], 0)))
    service = PerceptualMemoryService(repository=repository)

    await service.timeline(
        end_user_id=uuid4(),
        workspace_id=uuid4(),
        perceptual_type=None,
        page=1,
        pagesize=10,
        keyword="   ",
    )

    assert repository.timeline.await_args.kwargs["keyword"] is None
    assert repository.timeline.await_args.kwargs["start_at"] is None
    assert repository.timeline.await_args.kwargs["end_at_exclusive"] is None


async def test_service_converts_small_millisecond_bounds_as_milliseconds():
    repository = SimpleNamespace(timeline=AsyncMock(return_value=([], 0)))
    service = PerceptualMemoryService(repository=repository)

    await service.timeline(
        end_user_id=uuid4(),
        workspace_id=uuid4(),
        perceptual_type=None,
        page=1,
        pagesize=10,
        start_time=1000,
        end_time=1000,
    )

    kwargs = repository.timeline.await_args.kwargs
    assert kwargs["start_at"] == datetime(1970, 1, 1, 0, 0, 1)
    assert kwargs["end_at_exclusive"] == datetime(1970, 1, 1, 0, 0, 1, 1000)


async def test_service_handles_max_end_time_without_overflow():
    repository = SimpleNamespace(timeline=AsyncMock(return_value=([], 0)))
    service = PerceptualMemoryService(repository=repository)

    await service.timeline(
        end_user_id=uuid4(),
        workspace_id=uuid4(),
        perceptual_type=None,
        page=1,
        pagesize=10,
        start_time=253402300799998,
        end_time=253402300799998,
    )

    kwargs = repository.timeline.await_args.kwargs
    assert kwargs["start_at"] == datetime(9999, 12, 31, 23, 59, 59, 998000)
    assert kwargs["end_at_exclusive"] == datetime(9999, 12, 31, 23, 59, 59, 999000)


@pytest.mark.parametrize(
    ("field", "value"),
    [("start_time", 253402300799999), ("end_time", 253402300799999), ("start_time", -1)],
)
async def test_service_rejects_out_of_range_time_bounds(field, value):
    repository = SimpleNamespace(timeline=AsyncMock(return_value=([], 0)))
    service = PerceptualMemoryService(repository=repository)
    params = {
        "end_user_id": uuid4(),
        "workspace_id": uuid4(),
        "perceptual_type": None,
        "page": 1,
        "pagesize": 10,
        field: value,
    }

    with pytest.raises(LocalizedProfileError) as exc_info:
        await service.timeline(**params)

    assert exc_info.value.code == BizCode.INVALID_PARAMETER
    assert exc_info.value.status_code == 400
    repository.timeline.assert_not_awaited()


class _CapturePostgres:
    def __init__(self):
        self.statements = []

    @asynccontextmanager
    async def session(self):
        async def execute(statement):
            self.statements.append(statement)
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

        async def scalar(statement):
            self.statements.append(statement)
            return 1

        yield SimpleNamespace(execute=execute, scalar=scalar)


def _sql(statement) -> str:
    return str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )


async def test_repository_applies_type_keyword_time_and_exists():
    postgres = _CapturePostgres()

    await MemoryPerceptualRepository(postgres).timeline(
        end_user_id=uuid4(),
        workspace_id=uuid4(),
        perceptual_type=1,
        page=1,
        pagesize=10,
        keyword="100%_a",
        start_at=datetime(2026, 1, 1),
        end_at_exclusive=datetime(2026, 1, 2),
    )

    sql = _sql(postgres.statements[1])
    assert "memory_perceptual.perceptual_type = 1" in sql
    assert "memory_perceptual.file_name ILIKE" in sql
    assert "memory_perceptual.summary ILIKE" in sql
    assert "->> 'keywords'" in sql
    assert "ESCAPE '/'" in sql
    assert "100/%%/_a" in sql
    assert "memory_perceptual.created_time >= '2026-01-01 00:00:00'" in sql
    assert "memory_perceptual.created_time < '2026-01-02 00:00:00'" in sql
    assert "end_users.workspace_id =" in sql


async def test_repository_omits_filters_when_not_requested():
    postgres = _CapturePostgres()

    await MemoryPerceptualRepository(postgres).timeline(
        end_user_id=uuid4(),
        workspace_id=uuid4(),
        perceptual_type=None,
        page=1,
        pagesize=10,
    )

    sql = _sql(postgres.statements[1])
    assert "perceptual_type =" not in sql
    assert "ILIKE" not in sql
    assert "memory_perceptual.created_time >=" not in sql
    assert "memory_perceptual.created_time <" not in sql
