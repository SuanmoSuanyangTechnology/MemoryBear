"""Regression checks for the two emotion suggestion routes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.middleware.auth import SOURCE_EXTERNAL, MemoryPrincipal
from src.modules.emotion_analytics import routes
from src.permission_runtime import require_api_key_workspace_member


@pytest.mark.parametrize("endpoint", ["suggestions", "generate_suggestions"])
@pytest.mark.parametrize("active_member", [False, True])
def test_api_key_creator_membership(monkeypatch, endpoint, active_member):
    app = FastAPI()
    app.include_router(routes.router, prefix="/internal/v1")
    context = MemoryPrincipal(uuid4(), uuid4(), uuid4(), SOURCE_EXTERNAL, "apikey", "test")

    @app.middleware("http")
    async def authenticate(request, call_next):
        request.state.memory_context = context
        return await call_next(request)

    postgres = MagicMock()
    app.state.runtime = SimpleNamespace(postgres=postgres)
    db = AsyncMock()
    postgres.session.return_value.__aenter__.return_value = db
    creator = SimpleNamespace(
        id=uuid4(), tenant_id=context.tenant_id, is_active=True, is_superuser=False
    )
    db.get.return_value = SimpleNamespace(tenant_id=context.tenant_id, is_active=True)
    db.scalar.side_effect = [creator, object() if active_member else None]

    handler = AsyncMock()
    handler.read.return_value = {"data": {}}
    handler.generate_suggestions.return_value = {"data": {"health_summary": "", "suggestions": []}}
    monkeypatch.setattr(routes, "_handler", lambda request: handler)
    with TestClient(app) as client:
        response = client.post(
            f"/internal/v1/memory/emotion-memory/{endpoint}",
            json={"end_user_id": str(uuid4())},
        )

    assert response.status_code == (200 if active_member else 403)
    assert handler.read.await_count == int(active_member and endpoint == "suggestions")
    assert handler.generate_suggestions.await_count == int(
        active_member and endpoint == "generate_suggestions"
    )


def test_admin_suggestion_dependencies_unchanged():
    dependencies = {r.path.rsplit("/", 1)[-1]: r.dependencies for r in routes.admin_router.routes}
    assert dependencies["suggestions"] == dependencies["wordcloud"]
    assert len(dependencies["suggestions"]) == 1
    assert dependencies["suggestions"][0].dependency is not require_api_key_workspace_member
    assert not dependencies["generate_suggestions"]
