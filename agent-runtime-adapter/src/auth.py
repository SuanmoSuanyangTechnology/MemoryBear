"""Internal-plane auth for the agent runtime adapter.

Two channels, mirroring the other split services but implemented fully in the
open-source tree (only ``auth-sdk`` is needed, no ACLs):

- ``direct``: trust the ``X-User-Id`` / ``X-Tenant-Id`` / ``X-Workspace-Id``
  headers injected upstream; the security boundary is the NetworkPolicy.
- ``gateway``: verify the internal RS256 token forwarded as
  ``Authorization: Bearer`` against the identity JWKS (``aud`` = the adapter's
  internal audience) and take identity from the claims only.

Public paths are the health probes (and metrics); the model facade
``/internal/v1/model/*`` bypasses this middleware entirely because it
authenticates callers with the session-scoped ``dshr_`` token itself.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx
from auth_sdk.token import TokenVerifier
from error_core.envelope import fail
from fastapi import Request
from jose import JWTError
from observability_core.request_logging import log_request_failure, safe_failure_detail
from observability_core.trace import TRACE_ID_HEADER
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from .errors import (
    HTTP_STATUS_TO_BIZ_CODE,
    BizCode,
    BusinessException,
    code_name,
    http_status_for,
)
from .i18n import get_default_locale, translate
from .services.session_service import Principal

logger = logging.getLogger(__name__)

FACADE_PREFIX = "/internal/v1/model"
# The resource bridge authenticates with the session-scoped ``dshr_`` token in
# the same way as the facade, so it bypasses the internal-header middleware.
MCP_BRIDGE_PREFIX = "/internal/v1/agent-runtime/mcp"

_PUBLIC_PATHS = frozenset(
    {
        "/internal/v1/health/live",
        "/internal/v1/health/ready",
        "/internal/v1/metrics",
    }
)
_PUBLIC_PREFIXES = ("/ui",)


@dataclass(frozen=True)
class AgentRuntimeAuthConfig:
    auth_mode: str
    expected_aud: str
    jwks_url: str | None = None


def is_public_path(path: str) -> bool:
    if path in _PUBLIC_PATHS:
        return True
    return any(
        path == prefix or path.startswith(f"{prefix}/") for prefix in _PUBLIC_PREFIXES
    )


def is_facade_path(path: str) -> bool:
    return path == FACADE_PREFIX or path.startswith(f"{FACADE_PREFIX}/")


def is_mcp_bridge_path(path: str) -> bool:
    return path == MCP_BRIDGE_PREFIX or path.startswith(f"{MCP_BRIDGE_PREFIX}/")


def _unauthorized(detail: str) -> BusinessException:
    return BusinessException(detail, BizCode.UNAUTHORIZED)


def _principal_from_headers(request: Request) -> Principal:
    user_id = request.headers.get("X-User-Id", "")
    tenant_id = request.headers.get("X-Tenant-Id", "")
    workspace_id = request.headers.get("X-Workspace-Id", "") or ""
    if not user_id or not tenant_id:
        raise _unauthorized("missing identity headers")
    return Principal(
        user_id=user_id, tenant_id=tenant_id, workspace_id=workspace_id
    )


def _make_jwks_fetch(jwks_url: str):
    async def _fetch() -> list[dict]:
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(jwks_url)
            response.raise_for_status()
            payload = response.json()
        keys = payload.get("keys") if isinstance(payload, dict) else None
        return keys if isinstance(keys, list) else []

    return _fetch


def _auth_error(
    request: Request,
    status_code: int,
    detail: str,
    *,
    code: BizCode | None = None,
    exception: BaseException | None = None,
) -> JSONResponse:
    if code is None:
        code = HTTP_STATUS_TO_BIZ_CODE.get(status_code) or BizCode.UNAUTHORIZED
    message = translate("errors.common.unauthorized", get_default_locale())
    log_request_failure(
        request,
        status_code=status_code,
        response_code=code.value,
        error_code=code_name(code),
        message=safe_failure_detail(detail, "Authentication rejected"),
        exception=exception,
    )
    return JSONResponse(
        status_code=status_code,
        content=fail(code=code.value, msg=message, error=detail),
        headers={TRACE_ID_HEADER: getattr(request.state, "trace_id", "") or ""},
    )


class AgentRuntimeAuthMiddleware(BaseHTTPMiddleware):
    def __init__(
        self,
        app,
        config: AgentRuntimeAuthConfig,
        verifier: TokenVerifier | None = None,
    ) -> None:
        super().__init__(app)
        self._config = config
        if verifier is not None:
            self._verifier = verifier
        elif config.auth_mode == "gateway":
            if not config.jwks_url:
                raise RuntimeError(
                    "AGENT_RUNTIME_AUTH_MODE=gateway requires AGENT_RUNTIME_JWKS_URL"
                )
            self._verifier = TokenVerifier(jwks_fetch=_make_jwks_fetch(config.jwks_url))
        else:
            self._verifier = None

    async def dispatch(self, request: Request, call_next):
        path = request.url.path.rstrip("/") or "/"
        if is_public_path(path) or is_facade_path(path) or is_mcp_bridge_path(path):
            return await call_next(request)
        try:
            if self._config.auth_mode == "gateway":
                principal = await self._verify_internal_token(request)
            else:
                principal = _principal_from_headers(request)
        except BusinessException as exc:
            return _auth_error(
                request,
                http_status_for(exc.code),
                exc.message,
                code=exc.code if isinstance(exc.code, BizCode) else None,
                exception=exc,
            )
        request.state.principal = principal
        return await call_next(request)

    async def _verify_internal_token(self, request: Request) -> Principal:
        authorization = request.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            raise _unauthorized("missing internal token")
        token = authorization[len("Bearer ") :].strip()
        if not token:
            raise _unauthorized("missing internal token")
        assert self._verifier is not None
        try:
            payload = await self._verifier.verify_jwt(
                token, expected_aud=self._config.expected_aud
            )
        except (ValueError, JWTError) as exc:
            raise _unauthorized("invalid internal token") from exc
        user_id = payload.get("sub")
        tenant_id = payload.get("tenant_id")
        if not isinstance(user_id, str) or not user_id:
            raise _unauthorized("invalid token claims")
        if not isinstance(tenant_id, str) or not tenant_id:
            raise _unauthorized("invalid token claims")
        workspace_id = payload.get("workspace_id")
        return Principal(
            user_id=user_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id if isinstance(workspace_id, str) else "",
        )


def build_agent_runtime_auth_middleware(
    app, config: AgentRuntimeAuthConfig, verifier: TokenVerifier | None = None
) -> AgentRuntimeAuthMiddleware:
    return AgentRuntimeAuthMiddleware(app, config, verifier=verifier)


__all__ = [
    "AgentRuntimeAuthConfig",
    "AgentRuntimeAuthMiddleware",
    "FACADE_PREFIX",
    "MCP_BRIDGE_PREFIX",
    "build_agent_runtime_auth_middleware",
    "is_facade_path",
    "is_mcp_bridge_path",
    "is_public_path",
]
