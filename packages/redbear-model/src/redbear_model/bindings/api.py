"""仅限内网服务的引用接口，独立于用户和网关请求头。"""

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Literal
from uuid import UUID

from error_core.codes import BizCode
from error_core.messages import user_message
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette._utils import get_route_path

from . import application, client, identity, model, owners
from .contracts import (
    Apps,
    AppSpaces,
    Checked,
    EmbeddingModels,
    EmbeddingSelection,
    EmbeddingSwitch,
    ModelCandidates,
    ModelLookup,
    Owner,
    PlatformApps,
    PlatformModel,
    Query,
    References,
    Resolve,
    Validation,
    WorkspaceScope,
)


def authorized(request: Request) -> bool:
    if request.method != "POST" or get_route_path(request.scope) not in {
        client.PREFIX + "/query",
        client.PREFIX + "/resolve",
        client.PREFIX + "/prepare-switch",
        client.PREFIX + "/validate",
        client.PREFIX + "/embedding-models",
        client.PREFIX + "/candidates",
        client.PREFIX + "/platform-apps",
        client.PREFIX + "/app-spaces",
    }:
        return False
    secret = client.internal_token()
    tokens = request.headers.getlist(client._HEADER)
    return (
        bool(secret)
        and "authorization" not in request.headers
        and len(tokens) == 1
        and secrets.compare_digest(secret.encode(), tokens[0].encode())
    )


def _require(request: Request) -> None:
    if not authorized(request):
        raise HTTPException(status_code=403, detail="Forbidden")


def register_errors(app: FastAPI) -> None:
    """将提交时的引用校验失败映射为可重试的服务错误，避免泄露内部响应。"""

    async def on_error(request: Request, exc: Exception) -> JSONResponse:
        if isinstance(exc, client.Rejected):
            code, status = BizCode.STATE_CONFLICT, 409
        else:
            code, status = BizCode.SERVICE_UNAVAILABLE, 503
        locale = getattr(request.state, "locale", None) or getattr(request.state, "language", None)
        return JSONResponse(
            {"code": code, "msg": user_message(code, locale), "data": None}, status_code=status
        )

    app.add_exception_handler(client.Rejected, on_error)
    app.add_exception_handler(client.Unavailable, on_error)


def install(
    app: FastAPI,
    domain: Owner | Literal["model"],
    session: Callable[[Request], AbstractAsyncContextManager[AsyncSession]],
    *,
    prepare_switch: Callable[[UUID, UUID], Awaitable[None]] | None = None,
) -> None:
    register_errors(app)
    routes = APIRouter(
        prefix=client.PREFIX, dependencies=[Depends(_require)], include_in_schema=False
    )
    if domain == "model":

        @routes.post("/candidates")
        async def candidates(body: ModelLookup, request: Request) -> ModelCandidates:
            async with session(request) as db:
                return await db.run_sync(model.candidates, body)

        @routes.post("/embedding-models")
        async def embedding_models(body: EmbeddingSelection, request: Request) -> EmbeddingModels:
            async with session(request) as db:
                return await db.run_sync(model.embedding_models, body)

        @routes.post("/validate")
        async def validate(body: Validation, request: Request) -> Checked:
            try:
                async with session(request) as db:
                    await db.run_sync(model.validate, body)
            except client.Rejected as exc:
                raise HTTPException(409, "Model binding conflict") from exc
            except (SQLAlchemyError, client.Unavailable) as exc:
                raise HTTPException(503, "Validation unavailable") from exc
            return Checked(tenant_id=body.tenant_id, valid=True)

        app.include_router(routes)
        return

    if domain == "application":

        @routes.post("/app-spaces")
        async def app_spaces(body: Apps, request: Request) -> AppSpaces:
            async with session(request) as db:
                return await db.run_sync(application.app_spaces, body)

        @routes.post("/platform-apps")
        async def platform_apps(body: PlatformModel, request: Request) -> PlatformApps:
            async with session(request) as db:
                await asyncio.to_thread(owners.verify_public, body.tenant_id, [body.model_id])
                names = await db.run_sync(application.platform_app_names, body.model_id)
            return PlatformApps(**body.model_dump(), complete=True, names=names)

    if domain == "memory" and prepare_switch is not None:

        @routes.post("/prepare-switch")
        async def prepare_embedding_switch(body: EmbeddingSwitch) -> EmbeddingSwitch:
            if await asyncio.to_thread(client.active_tenant, body.workspace_id) != body.tenant_id:
                raise HTTPException(403, "Workspace scope mismatch")
            await prepare_switch(body.workspace_id, body.model_id)
            return body

    if domain == "identity":

        @routes.post("/resolve")
        async def resolve(body: Resolve, request: Request) -> dict[UUID, WorkspaceScope | None]:
            if body.include_embedding and body.tenant_id is None:
                raise HTTPException(403, "Tenant scope required")
            async with session(request) as db:
                scopes = await db.run_sync(
                    identity.resolve_local, body.workspace_ids, body.tenant_id if body.include_embedding else None
                )
                return {wid: scopes.get(wid) for wid in body.workspace_ids}

    @routes.post("/query")
    async def query(body: Query, request: Request) -> References:
        try:
            async with session(request) as db:
                return await db.run_sync(owners.query_local, domain, body)
        except (SQLAlchemyError, client.Unavailable) as exc:
            raise HTTPException(503, "Reference lookup unavailable") from exc

    app.include_router(routes)
