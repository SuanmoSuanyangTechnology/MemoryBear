"""Application-service internal-plane auth: direct trusts the upstream-asserted
identity; gateway delegates to the enterprise package.

The service has exactly ONE inbound channel: the gateway. There is no host-proxy
exemption and no direct user credential intake.

direct (community / standalone): the gateway terminates credentials and injects
the `X-App-*` identity headers; this path trusts them. Credentials arriving here
are neither verified nor consumed; the security boundary is the NetworkPolicy
admitting only the gateway pod. A stray bearer without identity headers fails
the header parse -> 401 "invalid principal headers"; actor is required on every
non-public path (fail-closed).
gateway (enterprise): policy implemented in the private enterprise-extensions
package (enterprise_ext.app.AppGatewayAuth, loaded lazily and delegated through
_load_gateway_auth; a missing package raises RuntimeError - loud misconfiguration
rather than silent downgrade; open-source builds cannot install it, so
AUTH_MODE=gateway is a configuration error there). Internal token verification
and ACL rule checks are performed by that handler; ACL rules come from the
shared Redis `acl:rules` key (see AppAuthConfig.redis). Non-bearer requests are
rejected by the handler itself (its legacy-header set is empty), so the
single-channel rule holds in both modes.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from auth_sdk.token import JwksUnavailableError
from error_core.codes import BizCode, code_name
from error_core.diagnostics import format_diagnostics
from error_core.envelope import fail
from fastapi import HTTPException, Request
from observability_core.trace import TRACE_ID_HEADER
from pydantic import ValidationError
from redbear_model.bindings.api import authorized as reference_authorized
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse, Response

from .api.dependencies import (
    API_KEY_ID_HEADER,
    Principal,
    principal_from_headers,
)
from .api.error_handlers import auth_rejection_content
from .errors import BusinessException, http_status_for
from .i18n import resolve_locale, translate
from .request_logging import log_request_failure, safe_failure_detail

logger = logging.getLogger(__name__)

_PUBLIC_PATHS = frozenset(
    {
        "/internal/v1/health/live",
        "/internal/v1/health/ready",
        # Prometheus scraping happens from the infrastructure network; the
        # endpoint is restricted by NetworkPolicy, not by identity.
        "/internal/v1/metrics",
    }
)

# Anonymous-by-contract paths carrying a variable segment. The conversation
# share view is public: the shared-link viewer holds no credentials, so the
# gateway forwards the request without terminating a user credential and no
# principal can be assembled. Read-only GET only.
#
# The whole public share-view surface (bare info path included) shares that
# contract: the viewer authenticates with a share access token that the route
# dependencies verify, so the gateway cannot assemble a principal for any of
# it. GET covers the read face, POST the token exchange / chat / regenerate /
# interaction writes, DELETE the two self-owned removals (revoke a share
# link, delete one's own message). PUT/PATCH stay authenticated.
#
# The citation download is anonymous by host contract too: the monolith route
# performs no permission check (the document UUID is the capability) and the
# console opens it as a top-level navigation with no credentials. Exact UUID,
# GET only.
_PUBLIC_PATH_PATTERNS = (
    (re.compile(r"^/internal/v1/apps/share/[^/]+$"), ("GET",)),
    (re.compile(r"^/internal/v1/public/share(?:$|/)"), ("GET", "POST", "DELETE")),
    (
        re.compile(r"^/internal/v1/apps/citations/[0-9a-fA-F-]{36}/download$"),
        ("GET",),
    ),
    # Operator face (market import orchestration / package approve / app import,
    # publish and export): calls come from the platform-admin BFF with the
    # service credential only, so there is no user bearer for this middleware to
    # verify. The route dependency `require_operator` validates
    # `X-Market-Internal-Token`, the platform role and the actor UUID, which
    # remains the authoritative gate on this cross-tenant surface; this
    # exemption only addresses the missing user bearer layer. Every method the
    # operator routes use must be listed.
    (re.compile(r"^/internal/v1/operator/"), ("GET", "HEAD", "POST", "PUT", "DELETE")),
    # Shared-link file upload: the viewer authenticates with a share access
    # token (the route dependency `get_share_user_id` verifies it), so the
    # gateway cannot assemble a platform principal. POST only, exact path.
    (
        re.compile(r"^/internal/v1/storage/share/files$"),
        ("POST",),
    ),
    # Workflow webhook: the contract carries no credential because the
    # publisher hands this URL to external systems (the monolith route had no
    # auth dependency either), so the gateway cannot assemble a principal. All
    # webhook methods are accepted; the trigger's configured method gate
    # applies inside the route. Single segment only, exact depth.
    (
        re.compile(r"^/internal/v1/workflows/triggers/webhook/[^/]+$"),
        ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"),
    ),
    # Home-page version card: anonymous by host contract (the monolith route
    # had no auth dependency — the dashboard shows it regardless of login
    # state). Exact path, GET only; the statistics/workspace cards stay
    # tenant-scoped behind the gateway-assembled principal.
    (re.compile(r"^/internal/v1/home-page/version$"), ("GET",)),
)


@dataclass
class AppAuthConfig:
    auth_mode: str = "direct"
    service_name: str = "application-service"
    jwks_url: str | None = None
    # ACL rule source for gateway mode: a redis.asyncio client, or a zero-arg
    # async callable returning one (main.py wires runtime.redis.client lazily so
    # no Redis connection is made at app build time). None -> no rules loaded
    # (fail-safe: every request denied). Consumed by the gateway handler only.
    redis: object | None = None
    # Deployment-scoped ACL names; main.py passes DB_NAME-derived values. The
    # defaults match the legacy global names for direct construction in tests.
    acl_rules_key: str = "acl:rules"
    acl_rules_changed_channel: str = "acl:rules:changed"


def is_public_path(path: str, method: str) -> bool:
    if path in _PUBLIC_PATHS or (method == "GET" and path in ("/healthz", "/ready")):
        return True
    return any(
        method in methods and pattern.match(path)
        for pattern, methods in _PUBLIC_PATH_PATTERNS
    )


def _load_gateway_auth(config: AppAuthConfig):
    """gateway-mode auth handler: private enterprise-extensions package, lazily loaded.

    Missing package -> RuntimeError (loud startup failure, no silent downgrade -
    fail-closed semantics; open-source builds cannot install it, so
    APPLICATION_SERVICE_AUTH_MODE=gateway is a configuration error there).
    """
    try:
        from enterprise_ext.app import AppGatewayAuth
    except ImportError as exc:
        raise RuntimeError(
            "APPLICATION_SERVICE_AUTH_MODE=gateway requires the private "
            "'enterprise-extensions' package (not installed in open-source builds)"
        ) from exc
    return AppGatewayAuth(config)


def _auth_error(
    request: Request,
    status_code: int,
    detail: str,
    *,
    exception: BaseException | None = None,
) -> JSONResponse:
    """Record early rejections without changing authentication decisions."""

    language = resolve_locale(
        explicit=request.query_params.get("lang"),
        language_type=request.headers.get("X-Language-Type"),
        accepted=request.headers.get("Accept-Language"),
    )
    log_request_failure(
        request,
        status_code=status_code,
        response_code=status_code,
        error_code="AUTHENTICATION_REJECTED",
        message=safe_failure_detail(detail, "Authentication rejected"),
        exception=exception,
    )
    return JSONResponse(
        status_code=status_code,
        content=auth_rejection_content(status_code, detail, language),
        headers={TRACE_ID_HEADER: request.state.trace_id},
    )


def auth_unavailable_content(language: str) -> dict[str, Any]:
    """Envelope for a transient credential-verification dependency outage."""

    return fail(
        code=BizCode.SERVICE_UNAVAILABLE.value,
        msg=translate("errors.common.service_unavailable", language),
        error=format_diagnostics(detail="authentication service unavailable"),
    )


def _auth_unavailable(request: Request, exc: BaseException) -> JSONResponse:
    """503 when credential verification could not run (JWKS/identity unreachable).

    Distinct from 401: the token was never checked, so the caller should retry
    instead of treating its credentials as rejected.
    """

    language = resolve_locale(
        explicit=request.query_params.get("lang"),
        language_type=request.headers.get("X-Language-Type"),
        accepted=request.headers.get("Accept-Language"),
    )
    code = BizCode.SERVICE_UNAVAILABLE
    detail = "authentication service unavailable"
    log_request_failure(
        request,
        status_code=503,
        response_code=code.value,
        error_code=code_name(code),
        message=safe_failure_detail(detail, "Authentication unavailable"),
        retryable=True,
        exception=exc,
    )
    return JSONResponse(
        status_code=503,
        content=auth_unavailable_content(language),
        headers={TRACE_ID_HEADER: request.state.trace_id},
    )


class AppAuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, app_auth: AppAuthConfig, gateway=None) -> None:
        super().__init__(app)
        self._app_auth = app_auth
        # gateway channel verification/ACL assembly lives in the enterprise
        # handler; direct needs no verifier — credentials are terminated
        # upstream. main.py builds the handler once and shares the instance
        # with the lifespan (which owns its start/stop); without it the lazy
        # load below preserves the original construction timing, including the
        # fail-closed RuntimeError when the package is missing.
        self._gateway = gateway
        if self._gateway is None and app_auth.auth_mode == "gateway":
            self._gateway = _load_gateway_auth(app_auth)

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if reference_authorized(request):
            return await call_next(request)
        if is_public_path(request.url.path, request.method):
            return await call_next(request)
        if self._gateway is not None:
            return await self._gateway_dispatch(request, call_next)
        # direct: the only path trusts the X-App-* identity headers injected by
        # the gateway after terminating credentials. Credentials are neither
        # verified nor consumed here; the boundary is the NetworkPolicy.
        try:
            principal = principal_from_headers(request)
        except BusinessException as exc:
            return _auth_error(
                request, http_status_for(exc.code), exc.message, exception=exc
            )
        request.state.principal = principal
        request.state.is_api_key = bool(request.headers.get(API_KEY_ID_HEADER))
        return await call_next(request)

    async def _gateway_dispatch(self, request: Request, call_next):
        """Channel decision delegated to enterprise_ext.app.AppGatewayAuth."""

        try:
            ctx = await self._gateway.authenticate(request)
        except HTTPException as exc:
            return _auth_error(request, exc.status_code, str(exc.detail), exception=exc)
        except JwksUnavailableError as exc:
            return _auth_unavailable(request, exc)
        except Exception as exc:
            return _auth_error(request, 401, "invalid token", exception=exc)
        if ctx is None:
            # Single inbound channel: the handler must never return a pass-through
            # here (its legacy-header set is empty); fail closed if one appears.
            return _auth_error(request, 401, "invalid token claims")
        # The token is authoritative for the key identity; a context header
        # that disagrees with the verified claims is a forged or stale binding
        # and must never reach the key gate.
        claims_key_id = getattr(ctx, "api_key_id", None) or None
        metadata_key_id = request.headers.get(API_KEY_ID_HEADER) or None
        if claims_key_id and metadata_key_id and claims_key_id != metadata_key_id:
            return _auth_error(request, 401, "api key id mismatch")
        # Empty strings are a valid wire form for absent optional claims (the
        # interpreter defaults a missing workspace_id to ""); normalize them and
        # fail closed if the remaining identity claims cannot form a Principal.
        try:
            principal = Principal(
                actor_id=ctx.user_id,
                tenant_id=ctx.tenant_id,
                workspace_id=ctx.workspace_id or None,
            )
        except ValidationError as exc:
            return _auth_error(request, 401, "invalid token claims", exception=exc)
        request.state.principal = principal
        request.state.is_api_key = bool(claims_key_id)
        return await call_next(request)


def build_app_auth_middleware(
    app, app_auth: AppAuthConfig, gateway=None
) -> AppAuthMiddleware:
    return AppAuthMiddleware(app, app_auth, gateway=gateway)


__all__ = [
    "AppAuthConfig",
    "AppAuthMiddleware",
    "auth_unavailable_content",
    "build_app_auth_middleware",
    "is_public_path",
]
