"""仅限内网服务的引用接口，独立于用户和网关请求头。"""

import asyncio
import secrets
from collections.abc import Callable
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
from starlette.types import ASGIApp, Receive, Scope, Send

from . import application, client, identity, model, owners
from .community import Host
from .contracts import (
    Apps,
    AppSpaces,
    Checked,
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
    path = get_route_path(request.scope)
    tokens = request.headers.getlist(client._HEADER)
    if request.method != "POST" or "authorization" in request.headers or len(tokens) != 1:
        return False
    host = getattr(request.app.state, "reference_host", None)
    if host is not None:
        prefix = client.PREFIX + "/"
        if not path.startswith(prefix):
            return False
        if not hasattr(request.state, "reference_caller"):
            request.state.reference_caller = host.caller(path[len(prefix):], tokens[0])
        return request.state.reference_caller is not None
    if path not in {
        client.PREFIX + "/query",
        client.PREFIX + "/resolve",
        client.PREFIX + "/validate",
        client.PREFIX + "/candidates",
        client.PREFIX + "/platform-apps",
        client.PREFIX + "/app-spaces",
    }:
        return False
    secret = client.internal_token()
    return bool(secret) and secrets.compare_digest(secret.encode(), tokens[0].encode())


def _community_guard(app: ASGIApp) -> ASGIApp:
    """内部路径先验证服务身份，拒绝后不再进入用户鉴权或解析请求体。"""
    async def guard(scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and get_route_path(scope).startswith(client.PREFIX + "/")
            and not authorized(Request(scope))
        ):
            await JSONResponse({"detail": "Forbidden"}, status_code=403)(scope, receive, send)
            return
        await app(scope, receive, send)

    return guard


def _require(request: Request) -> None:
    if not authorized(request):
        raise HTTPException(status_code=403, detail="Forbidden")


def register_errors(app: FastAPI) -> None:
    """将引用接口异常映射为可重试的服务错误，避免泄露内部响应。"""

    async def on_error(request: Request, exc: Exception) -> JSONResponse:
        code = BizCode.SERVICE_UNAVAILABLE
        locale = getattr(request.state, "locale", None) or getattr(request.state, "language", None)
        return JSONResponse(
            {"code": code, "msg": user_message(code, locale), "data": None}, status_code=503
        )

    app.add_exception_handler(client.Unavailable, on_error)


def install_community(
    app: FastAPI,
    session: Callable[[Request], AbstractAsyncContextManager[AsyncSession]],
    host: Host,
) -> None:
    _register_host(app, host)
    for domain in ("identity", "application", "knowledge"):
        if domain not in host.independent:
            install(app, domain, session, host=host)


def _register_host(app: FastAPI, host: Host | None) -> None:
    register_errors(app)
    app.state.reference_host = host
    if host is not None:
        app.add_middleware(_community_guard)


def install(
    app: FastAPI,
    domain: Owner | Literal["model"],
    session: Callable[[Request], AbstractAsyncContextManager[AsyncSession]],
    *,
    host: Host | None = None,
) -> None:
    merged = host is not None and host.role == "api"
    if not merged:
        _register_host(app, host)
    prefix = f"{client.PREFIX}/{domain}" if merged else client.PREFIX
    routes = APIRouter(
        prefix=prefix, dependencies=[Depends(_require)], include_in_schema=False
    )
    if domain == "model" and host is None:

        @routes.post("/candidates")
        async def candidates(body: ModelLookup, request: Request) -> ModelCandidates:
            async with session(request) as db:
                return await db.run_sync(model.candidates, body)

    if domain == "model":

        @routes.post("/validate")
        async def validate(body: Validation, request: Request) -> Checked:
            try:
                async with session(request) as db:
                    await db.run_sync(model.validate, body)
            except client.Rejected as exc:
                raise HTTPException(409, "Public model scope mismatch") from exc
            except (SQLAlchemyError, client.Unavailable) as exc:
                raise HTTPException(503, "Validation unavailable") from exc
            return Checked(tenant_id=body.tenant_id, valid=True)

        app.include_router(routes)
        return

    if domain == "application" and host is None:

        @routes.post("/app-spaces")
        async def app_spaces(body: Apps, request: Request) -> AppSpaces:
            async with session(request) as db:
                return await db.run_sync(application.app_spaces, body)

        @routes.post("/platform-apps")
        async def platform_apps(body: PlatformModel, request: Request) -> PlatformApps:
            async with session(request) as db:
                await asyncio.to_thread(client.verify_public, body.tenant_id, [body.model_id])
                names = await db.run_sync(application.platform_app_names, body.model_id)
            return PlatformApps(**body.model_dump(), complete=True, names=names)

    if domain == "identity":

        @routes.post("/resolve")
        async def resolve(body: Resolve, request: Request) -> dict[UUID, WorkspaceScope | None]:
            if host and body.include_embedding and request.state.reference_caller != "memory":
                raise HTTPException(403, "Forbidden")
            if body.include_embedding and body.tenant_id is None:
                raise HTTPException(403, "Tenant scope required")
            async with session(request) as db:
                scopes = await db.run_sync(
                    identity.resolve_local, body.workspace_ids,
                    body.tenant_id if body.include_embedding else None,
                )
                if host and body.tenant_id is not None and any(
                    scope.tenant_id != body.tenant_id for scope in scopes.values()
                ):
                    raise HTTPException(403, "Workspace scope mismatch")
                return {wid: scopes.get(wid) for wid in body.workspace_ids}

    @routes.post("/query")
    async def query(body: Query, request: Request) -> References:
        try:
            async with session(request) as db:
                if merged:
                    db.info["community_api"] = host
                return await db.run_sync(owners.query_local, domain, body)
        except (SQLAlchemyError, client.Unavailable) as exc:
            raise HTTPException(503, "Reference lookup unavailable") from exc

    app.include_router(routes)
