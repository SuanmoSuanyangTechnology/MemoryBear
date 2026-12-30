"""Model-service internal-plane auth: direct trusts the upstream-asserted
identity; gateway delegates to the enterprise package.

Both modes require a tenant-scoped ops JWT verified via JWKS and ACL for billing.
Other direct routes trust the `X-Model-*` identity
headers injected by the upstream (the gateway in split deployments after
terminating credentials, the host proxy in legacy wiring). Credentials
arriving here are neither verified nor consumed; the security boundary is the
NetworkPolicy admitting only the gateway + host proxy pods. Actor is required
on the management plane and optional on invoke/validate (the same per-path
rule as before); no resolvable identity headers -> 401 "invalid principal
headers".
gateway: enterprise policy implemented in the private enterprise-extensions
package (enterprise_ext.model.ModelGatewayAuth, loaded lazily and delegated
through _load_gateway_auth; a missing package raises RuntimeError - loud
misconfiguration rather than silent downgrade; open-source builds cannot
install it, so AUTH_MODE=gateway is a configuration error there). Internal
token verification and ACL rule checks are performed by that handler; ACL
rules come from the shared Redis `acl:rules` key (see ModelAuthConfig.redis).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx
from auth_sdk.acl_refresher import AclRefresher
from auth_sdk.billing import ENDPOINTS
from auth_sdk.http import InboundInterceptor
from auth_sdk.schema import UserContext
from auth_sdk.token import JwksUnavailableError, TokenVerifier
from fastapi import HTTPException, Request
from observability_core.request_logging import log_request_failure, safe_failure_detail
from observability_core.trace import TRACE_ID_HEADER
from pydantic import ValidationError
from redbear_model.bindings.api import authorized as reference_authorized
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse, Response

from .api.dependencies import (
    InvokePrincipal,
    Principal,
    invoke_principal_from_headers,
    principal_from_headers,
)
from .api.schemas.common import fail
from .errors import (
    HTTP_STATUS_TO_BIZ_CODE,
    BizCode,
    BusinessException,
    code_name,
    http_status_for,
)
from .i18n import resolve_locale, translate

logger = logging.getLogger(__name__)

_PUBLIC_PATHS = frozenset(
    {
        "/internal/v1/health/live",
        "/internal/v1/health/ready",
        "/internal/v1/metrics",
    }
)

# 运行面（invoke）放行无用户身份的调用方（Celery worker / 后台任务）；管理面 actor 一律必填。
# 宿主 SSO、记忆任务可无 actor。真实试调仍需可信租户，独立巡检另验专用身份。
_ACTOR_OPTIONAL_PATHS = frozenset(
    {"/internal/v1/invoke", "/internal/v1/speech", "/internal/v1/models/validate"}
)


def _parse_principal(request: Request) -> Principal | InvokePrincipal:
    """运行面按路径放行无 actor 主体；其余路径 actor 必填（fail-closed）。"""

    path = request.url.path.rstrip("/") or "/"
    if path in _ACTOR_OPTIONAL_PATHS:
        return invoke_principal_from_headers(request)
    return principal_from_headers(request)


@dataclass
class ModelAuthConfig:
    auth_mode: str = "direct"
    service_name: str = "model-service"
    jwks_url: str | None = None
    # ACL rule source for gateway mode and direct billing: a redis.asyncio client, or a zero-arg
    # async callable returning one (main.py wires runtime.redis.client lazily so
    # no Redis connection is made at app build time). None -> no rules loaded
    # (fail-safe: every request denied).
    redis: object | None = None
    # Deployment-scoped ACL names; main.py passes DB_NAME-derived values. The
    # defaults match the legacy global names for direct construction in tests.
    acl_rules_key: str = "acl:rules"
    acl_rules_changed_channel: str = "acl:rules:changed"


class DirectBillingAuth:
    """direct 模式只对计费接口启用 SDK 验签和 ACL，不依赖企业扩展。"""

    def __init__(self, config: ModelAuthConfig) -> None:
        self.config = config
        self.acl = AclRefresher(
            self._redis, key=config.acl_rules_key, channel=config.acl_rules_changed_channel
        )
        self.interceptor = InboundInterceptor(
            TokenVerifier(jwks_fetch=self._fetch_jwks), self.acl, config.service_name
        )

    async def _redis(self):
        redis = self.config.redis
        return await redis() if callable(redis) else redis

    async def _fetch_jwks(self) -> list[dict]:
        if not self.config.jwks_url:
            raise JwksUnavailableError("Missing model service JWKS URL")
        try:
            async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                response = await client.get(self.config.jwks_url)
                response.raise_for_status()
                data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise JwksUnavailableError("Cannot fetch billing keys") from exc
        keys = data.get("keys") if isinstance(data, dict) else None
        if not isinstance(keys, list) or not all(isinstance(k, dict) for k in keys):
            raise JwksUnavailableError("Malformed billing keys")
        return keys

    async def authenticate(self, request: Request) -> UserContext:
        await self.acl.ensure_loaded()
        return await self.interceptor.authenticate(request)


def is_public_path(path: str, method: str) -> bool:
    return path in _PUBLIC_PATHS or (method == 'GET' and path in ('/healthz', '/ready'))


def _load_gateway_auth(config: ModelAuthConfig):
    """gateway 模式认证处理器：私有 enterprise-extensions 惰性加载。

    缺失即 RuntimeError（启动期响亮失败，不静默降级，与 fail-closed 语义一致；
    开源构建装不到该包，AUTH_MODE=gateway 属配置错误）。
    """
    try:
        from enterprise_ext.model import ModelGatewayAuth
    except ImportError as exc:
        raise RuntimeError(
            "AUTH_MODE=gateway requires the private 'enterprise-extensions' "
            "package (not installed in open-source builds)"
        ) from exc
    return ModelGatewayAuth(config)


def _auth_error(
    request: Request,
    status_code: int,
    detail: str,
    *,
    code: BizCode | None = None,
    exception: BaseException | None = None,
) -> JSONResponse:
    """Record early rejections without changing authentication decisions."""

    language = resolve_locale(
        explicit=request.query_params.get("lang"),
        language_type=request.headers.get("X-Language-Type"),
        accepted=request.headers.get("Accept-Language"),
    )
    message = translate(
        "errors.common.service_unavailable"
        if status_code == 503
        else "errors.common.unauthorized",
        language,
    )
    if code is None:
        code = HTTP_STATUS_TO_BIZ_CODE.get(status_code)
    if code is None:
        code = (
            BizCode.INTERNAL_ERROR if status_code >= 500 else BizCode.BAD_REQUEST
        )
    log_request_failure(
        request,
        status_code=status_code,
        response_code=code.value,
        error_code=code_name(code),
        message=safe_failure_detail(detail, "Authentication rejected"),
        retryable=True if status_code == 503 else None,
        exception=exception,
    )
    return JSONResponse(
        status_code=status_code,
        content=fail(code=code.value, msg=message, error=detail),
        headers={TRACE_ID_HEADER: request.state.trace_id} if getattr(request.state, 'trace_id', None) else None,
    )


class ModelAuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, model_auth: ModelAuthConfig, gateway=None,
                 direct_billing: DirectBillingAuth | None = None) -> None:
        super().__init__(app)
        self._direct_billing = direct_billing
        if model_auth.auth_mode == "direct" and self._direct_billing is None:
            self._direct_billing = DirectBillingAuth(model_auth)
        # gateway channel-1 verification/ACL assembly lives in the enterprise
        # handler. main.py builds the handler once and shares the instance
        # with the lifespan (which owns its start/stop); without it the lazy
        # load below preserves the original construction timing, including the
        # fail-closed RuntimeError when the package is missing.
        self._gateway = gateway
        if self._gateway is None and model_auth.auth_mode == "gateway":
            self._gateway = _load_gateway_auth(model_auth)

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if reference_authorized(request):
            return await call_next(request)
        if is_public_path(request.url.path, request.method):
            return await call_next(request)
        if self._gateway is not None:
            return await self._verified_dispatch(request, call_next, self._gateway)
        if f"{request.method} {request.url.path}" in ENDPOINTS["model-service"]:
            if self._direct_billing is None:
                return _auth_error(request, 403, "Billing verification unavailable")
            return await self._verified_dispatch(request, call_next, self._direct_billing)
        # direct: the only path trusts the X-Model-* identity headers injected
        # by the upstream (gateway after terminating credentials / host proxy
        # wiring). Credentials are neither verified nor consumed here — the
        # gateway already terminated them; the boundary is the NetworkPolicy.
        # A stray bearer without identity headers fails the header parse → 401.
        try:
            principal = _parse_principal(request)
        except BusinessException as exc:
            return _auth_error(
                request,
                http_status_for(exc.code),
                exc.message,
                code=exc.code,
                exception=exc,
            )
        request.state.principal = principal
        return await call_next(request)

    async def _verified_dispatch(self, request: Request, call_next, verifier):
        """两种模式复用已验证的服务身份和租户。"""

        try:
            ctx = await verifier.authenticate(request)
        except HTTPException as exc:
            return _auth_error(request, exc.status_code, str(exc.detail), exception=exc)
        except JwksUnavailableError as exc:
            return _auth_error(
                request,
                503,
                "authentication service unavailable",
                code=BizCode.SERVICE_UNAVAILABLE,
                exception=exc,
            )
        except Exception as exc:
            return _auth_error(request, 401, "invalid token", exception=exc)
        if ctx is None:
            # 通道 2：宿主代理直连豁免（过渡态，NetworkPolicy 兜底受信来源）
            if request.url.path.startswith('/internal/v1/billing/'):
                return _auth_error(request, 403, 'Billing requires gateway service verification; host proxy is unsupported')
            return await call_next(request)
        # Empty strings are a valid wire form for absent optional claims (the
        # interpreter defaults a missing workspace_id to ""); normalize them and
        # fail closed if the remaining identity claims cannot form a Principal.
        try:
            principal = Principal(
                actor_id=ctx.user_id,
                actor_name=None,
                tenant_id=ctx.tenant_id,
                workspace_id=ctx.workspace_id or None,
            )
        except ValidationError as exc:
            return _auth_error(request, 401, "invalid token claims", exception=exc)
        request.state.verified_caller_service = getattr(ctx, "caller_service", None)
        request.state.verified_auth_type = getattr(ctx, 'auth_type', None)
        request.state.is_api_key = getattr(ctx, "auth_type", None) == "api_key" and bool(getattr(ctx, "api_key_id", None))
        request.state.principal = principal
        return await call_next(request)


def build_model_auth_middleware(
    app, model_auth: ModelAuthConfig, gateway=None
) -> ModelAuthMiddleware:
    return ModelAuthMiddleware(app, model_auth, gateway=gateway)


__all__ = [
    "ModelAuthConfig",
    "ModelAuthMiddleware",
    "build_model_auth_middleware",
    "is_public_path",
    "BizCode",
]
