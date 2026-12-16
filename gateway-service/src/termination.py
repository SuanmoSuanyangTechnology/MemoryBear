"""Shared credential-termination pipeline for the direct and gateway strategies.

Both deployment shapes terminate credentials at the gateway and differ only in
the exit: the community direct strategy injects identity headers; the enterprise
gateway strategy (enterprise-extensions) additionally issues an internal token.
Keeping the judgment here, once, prevents the two shapes from drifting:

    verify signature → logout blacklist → identity snapshot (fail-closed)
    → disabled/tenant/password-reset checks → per-user rate limit
    → request.state.identity → inject identity headers (generic trio + the
      authenticated face + service profile).

Requests under API_KEY_PATH_PREFIXES take the API-key variant (snapshot +
QPS/daily quota). Failure texts match the enterprise flow this was migrated
from, so both shapes reject identically.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC
from typing import TYPE_CHECKING

from auth_sdk.schema import ApiKeyContext, UserContext
from auth_sdk.snapshot import SnapshotNotFound, SnapshotUnavailable
from error_core import BizCode
from fastapi import Request
from jose.exceptions import JWTError

from . import redis as gredis
from .auth_strategy import AuthResult
from .config import settings
from .metrics import (
    gateway_auth_unavailable_total,
    gateway_blacklist_check_failed_total,
    gateway_limiter_fail_open_total,
)
from .ratelimit import FixedWindowRateLimiter

if TYPE_CHECKING:
    # Annotation use only: middleware.py imports auth_strategy at module level,
    # a runtime import here would close the cycle.
    from .middleware import GatewayDeps

logger = logging.getLogger(__name__)

# Per-service identity-header profile layered on top of the generic trio: the
# names match what each downstream service already reads (no new generic
# headers). Unknown services / unrouted paths (stub) get the trio only.
_PROFILE_HEADERS: dict[str, tuple[str, str, str]] = {
    "kb": ("X-KB-Actor-ID", "X-KB-Tenant-ID", "X-KB-Workspace-ID"),
    "model-service": ("X-Model-Actor-ID", "X-Model-Tenant-ID", "X-Model-Workspace-ID"),
    "application-service": ("X-App-Actor-ID", "X-App-Tenant-ID", "X-App-Workspace-ID"),
}

# The face the credentials were terminated on, injected for every downstream as the
# generic ``x-source``: the API-key face is external (``ex_api``), every other route
# is an internal call (``in_api``). A fact about the request rather than about the
# target, so both variants below set it without consulting the route table.
SOURCE_EXTERNAL = "ex_api"
SOURCE_INTERNAL = "in_api"


def _v1_fail(code: int, msg: str, error: str | None = None) -> dict:
    """构造统一失败信封（对齐宿主 app.core.response_utils.fail）。"""
    return {"code": code, "msg": msg, "data": {},
            "error": msg if error is None else error,
            "time": int(time.time() * 1000)}


# 认证拒绝的客户端可见文案（对齐 error-core 目录 zh/en）。
_AUTH_MESSAGES: dict[str, dict[int, str]] = {
    "zh": {
        2001: "请先登录",
        2002: "登录凭证无效",
        2004: "登录凭证已失效",
        4009: "无权访问该资源",
        10003: "服务暂时不可用",
    },
    "en": {
        2001: "Authentication required",
        2002: "Invalid credentials",
        2004: "Credentials are no longer valid",
        4009: "No access to this resource",
        10003: "Service temporarily unavailable",
    },
}


def _auth_fail(request: Request, status_code: int, code: int, detail: str) -> AuthResult:
    """认证拒绝统一信封：code 为业务码，error 保留诊断 detail。"""
    language = request.headers.get("x-language-type", "").lower()
    messages = _AUTH_MESSAGES["en" if language.startswith("en") else "zh"]
    body = _v1_fail(code, messages[code], error=detail)
    return AuthResult(status_code=status_code, detail=detail, body=body)


def _unavailable(request: Request, detail: str) -> AuthResult:
    """Backend state unobtainable → 503/10003 (retryable). The credential was
    never judged, so a 401 here would trigger client-side logout storms."""
    language = request.headers.get("x-language-type", "").lower()
    messages = _AUTH_MESSAGES["en" if language.startswith("en") else "zh"]
    code = int(BizCode.SERVICE_UNAVAILABLE)
    return AuthResult(
        status_code=503, detail=detail,
        body=_v1_fail(code, messages[code], error=detail),
        headers={"Retry-After": "1"})


def _extract_api_key(request: Request) -> str | None:
    """API key extraction: Authorization: Bearer <key> first, then X-API-Key
    (mirrors the monolith extract_api_key_from_request semantics — under the
    /v1/ prefix a Bearer value is an API key, not a user JWT)."""
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        key = auth.removeprefix("Bearer ").strip()
        if key:
            return key
    return request.headers.get("x-api-key") or None


def _api_key_scope_denied(request: Request, ctx: ApiKeyContext) -> bool:
    """Route-declared scope gate (all-of, matching the monolith
    @require_api_key semantics): a key may only use routes whose required scopes
    it carries. No target route means the request is never forwarded (stub /
    unrouted), so nothing downstream is reachable; a resolved route with an empty
    required_scopes is a misconfiguration and denies — never let a missing
    declaration widen every key's reach."""
    route = getattr(request.state, "target_route", None)
    if route is None:
        return False
    if not route.required_scopes:
        logger.warning(
            "api key denied: route declares no required_scopes: %s",
            request.url.path,
        )
        return True
    # Snapshot values come from Redis (external boundary): a null/absent scopes
    # field must deny, not raise.
    return not set(route.required_scopes).issubset(ctx.scopes or ())


def _api_key_path_denied(request: Request) -> str | None:
    """Route-declared API-key path allowlist gate.

    Returns ``"path"`` (the path is not in the v1 contract at all), ``"method"``
    (the path is in the contract but this method is not open) or ``None``
    (allowed). Opt-in: a route without ``api_key_paths`` keeps its previous
    behaviour, and an unrouted request stays on the stub/404 path.

    Matched against the *external* path (``request.url.path``), the same source
    the middleware resolves routes on — templates are declared as ``/v1/...``.
    """
    route = getattr(request.state, "target_route", None)
    if route is None:
        return None
    return route.api_key_path_verdict(request.method, request.url.path)


def _profile_headers(
    request: Request, actor_id: str, tenant_id: str, workspace_id: str
) -> dict[str, str]:
    """Service-specific identity headers for the resolved target route
    (no route / unknown service → none, e.g. stub semantics)."""
    route = getattr(request.state, "target_route", None)
    names = _PROFILE_HEADERS.get(route.service) if route is not None else None
    if names is None:
        return {}
    return dict(zip(names, (actor_id, tenant_id, workspace_id), strict=False))


async def terminate_user(request: Request, deps: GatewayDeps) -> AuthResult:
    """User JWT path (/api/, /stub, ...): verify/blacklist/snapshot → per-user
    rate limit → identity context + injected headers + audit event.

    Invalid credentials reject 401; backend unavailability rejects 503/10003
    (retryable) so clients never mistake a cache outage for a logout. Success
    writes request.state.identity for stub echo / downstream consumers.
    """
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return _auth_fail(request, 401, 2001, "missing token")
    token = auth.removeprefix("Bearer ").strip()
    try:
        payload = await deps.verifier.verify_jwt(token, token_type="access")
    except (
        JWTError,
        ValueError,
    ) as exc:  # every verify_jwt failure: signature/aud/type/missing key
        logger.warning("token verification failed: %s", exc)
        return _auth_fail(request, 401, 2002, "invalid token")
    # Token-level logout invalidation: logout / single-session kick /
    # refresh-replace write token_blacklist:{jti} on the monolith side.
    jti = payload.get("jti")
    if jti is not None:
        try:
            blacklisted = await deps.reader.is_token_blacklisted(jti)
        except SnapshotUnavailable as exc:
            # Fail-open (monolith parity): forced-logout propagation cannot
            # outlive a Redis outage; rejecting here would turn a cache outage
            # into a platform-wide re-login. Metric + log keep it observable.
            gateway_blacklist_check_failed_total.inc()
            logger.warning(
                "blacklist check bypassed (redis unavailable): jti=%s: %s", jti, exc)
            blacklisted = False
        if blacklisted:
            return _auth_fail(request, 401, 2004, "token blacklisted")
    try:
        snap = await deps.reader.get_user_snapshot(payload["sub"])
    except SnapshotNotFound:
        # identity confirmed the user no longer exists: invalid, not retryable.
        return _auth_fail(request, 401, 2001, "user not found")
    except SnapshotUnavailable as exc:
        gateway_auth_unavailable_total.labels("user", "snapshot").inc()
        logger.warning("user snapshot unavailable: sub=%s: %s", payload.get("sub"), exc)
        return _unavailable(request, "auth unavailable")
    if snap.disabled or not snap.tenant_active:
        return _auth_fail(request, 401, 4009, "account disabled")
    # token_invalidated_before: tokens issued before a password reset are stale.
    # Snapshots store naive UTC (utcnow_naive); normalize to a UTC timestamp for
    # the comparison against the int iat claim.
    invalidated = snap.token_invalidated_before
    if invalidated is not None:
        reset_ts = invalidated.replace(tzinfo=UTC).timestamp()
        if payload.get("iat", 0) < reset_ts:
            return _auth_fail(request, 401, 2004, "token invalidated")
    # Per-user fixed-window limit, counted only after verification succeeds.
    # fail-open: any Redis failure bypasses the limit (availability over
    # strictness) and is logged; over limit → 429 with rate-limit headers
    # (middleware passes them through).
    limiter = FixedWindowRateLimiter(
        redis=gredis.redis
    )  # lazy module singleton, read at call time
    try:
        allowed, rl_headers = await limiter.check(
            f"user:{payload['sub']}",
            limit=settings.user_rate_limit_per_minute,
            window_seconds=60,
        )
        if not allowed:
            return AuthResult(
                status_code=429, detail="rate limit exceeded", headers=rl_headers
            )
    except Exception:  # noqa: BLE001 - rate-limit backend intentionally fails open
        logger.warning("user rate limit bypassed (redis down): sub=%s", payload["sub"])
    ctx = UserContext(
        user_id=payload["sub"],
        tenant_id=snap.tenant_id,
        workspace_id=snap.workspace_id,
        roles=snap.roles,
    )
    request.state.identity = ctx  # stub echo + downstream consumers (ctx object)
    identity_headers = {
        "x-user-id": ctx.user_id,
        "x-tenant-id": ctx.tenant_id,
        "x-workspace-id": ctx.workspace_id,
        "x-source": SOURCE_INTERNAL,
    }
    identity_headers.update(
        _profile_headers(request, ctx.user_id, ctx.tenant_id, ctx.workspace_id)
    )
    return AuthResult(
        identity_headers=identity_headers,
        audit_event={
            "event_type": "auth.granted",
            "actor_id": ctx.user_id,
            "tenant_id": ctx.tenant_id,
            "target": f"{request.method} {request.url.path}",
            "result": "ok",
        },
    )


async def terminate_api_key(request: Request, deps: GatewayDeps) -> AuthResult:
    """API-key path (/v1/): snapshot (fail-closed) → route scope gate →
    QPS + daily quota → identity context + injected headers + audit event.

    The key acts on behalf of its creator: the actor everywhere (headers,
    audit) is the creator user_id, the same subject the enterprise internal
    token carries.
    """
    api_key = _extract_api_key(request)
    if api_key is None:
        # /v1 契约：未携带 Key → 400 / code 3007（API_KEY_NOT_FOUND）
        body = _v1_fail(3007, "请求未携带 API Key")
        return AuthResult(status_code=400, detail="missing api key", body=body)
    try:
        ctx = await deps.reader.get_api_key_snapshot(api_key)
    except SnapshotUnavailable as exc:
        # Snapshot state unobtainable (Redis + identity backfill) → 503
        # retryable, never 401/3009: the key was not judged invalid.
        gateway_auth_unavailable_total.labels("api_key", "snapshot").inc()
        logger.warning("api key snapshot unavailable: %s", exc)
        return _unavailable(request, "auth unavailable")
    if ctx is None:
        body = _v1_fail(3009, "API Key 无效")
        return AuthResult(status_code=401, detail="invalid api key", body=body)
    if ctx.user_id is None:
        # No creator subject (deleted creator / stale snapshot): reject fast —
        # an ak:* placeholder must never reach downstream services.
        body = _v1_fail(3009, "API Key 无效")
        return AuthResult(status_code=401, detail="invalid api key", body=body)
    # Authorization before quota: an out-of-scope call must not consume the
    # key's QPS/daily budget (monolith order: scope check before rate limits).
    if _api_key_scope_denied(request, ctx):
        # /v1 契约：权限范围不足 → 403 / code 3012（API_KEY_INVALID_SCOPE）
        return AuthResult(
            status_code=403,
            detail="insufficient scope",
            body=_v1_fail(3012, "API Key 权限不足"),
        )
    # Path allowlist before quota, for the same reason as the scope gate above:
    # an out-of-contract call must not consume the key's QPS/daily budget.
    denied = _api_key_path_denied(request)
    if denied == "path":
        # /v1 契约：路径不在契约内 → 403 / code 3001（FORBIDDEN）。Not 3012:
        # no scope can unlock a path that was never opened, so reusing the scope
        # code would send integrators chasing a permission fix that cannot work.
        return AuthResult(
            status_code=403,
            detail="api key path not allowed",
            body=_v1_fail(3001, "无权限访问该路径", "该路径未对 API Key 开放"),
        )
    if denied == "method":
        # /v1 契约：路径在契约内、方法未开放 → 405 / code 1000（BAD_REQUEST）
        return AuthResult(
            status_code=405,
            detail="api key method not allowed",
            body=_v1_fail(1000, "不支持的请求方法"),
        )
    if not ctx.rate_limit_disabled:
        fail_open = settings.rate_limit_fail_mode == "open"
        for check, limit in (
            (deps.limiter.check_qps, ctx.rate_limit),
            (deps.limiter.check_daily_requests, ctx.daily_request_limit),
        ):
            if limit is None:
                continue
            try:
                allowed, headers = await check(ctx.api_key_id, limit)
            except SnapshotUnavailable as exc:
                # RATE_LIMIT_FAIL_MODE=closed (default): quota unverifiable →
                # 503 retryable; open: serve without enforcement (rollback lever).
                if not fail_open:
                    gateway_auth_unavailable_total.labels("api_key", "limiter").inc()
                    logger.warning(
                        "api key quota state unavailable: key=%s: %s",
                        ctx.api_key_id, exc)
                    return _unavailable(request, "rate limit unavailable")
                gateway_limiter_fail_open_total.inc()
                logger.warning(
                    "api key rate limit bypassed (RATE_LIMIT_FAIL_MODE=open): "
                    "key=%s: %s", ctx.api_key_id, exc)
                continue
            if not allowed:
                return AuthResult(
                    status_code=429, detail="rate limit exceeded", headers=headers
                )
    request.state.identity = ctx  # /v1/stub echo (ctx object, not header strings)
    identity_headers = {
        "x-api-key-id": ctx.api_key_id,
        "x-tenant-id": ctx.tenant_id,
        "x-workspace-id": ctx.workspace_id,
        "x-source": SOURCE_EXTERNAL,
    }
    identity_headers.update(
        _profile_headers(request, ctx.user_id, ctx.tenant_id, ctx.workspace_id)
    )
    return AuthResult(
        identity_headers=identity_headers,
        audit_event={
            "event_type": "api_key.granted",
            "actor_id": ctx.user_id,
            "tenant_id": ctx.tenant_id,
            "target": f"{request.method} {request.url.path}",
            "result": "ok",
        },
    )


async def terminate(request: Request, deps: GatewayDeps) -> AuthResult:
    """Route by credential type: API_KEY_PATH_PREFIXES → API-key variant,
    everything else → user JWT variant (same split the strategies used)."""
    if request.url.path.startswith(settings.API_KEY_PATH_PREFIXES):
        return await terminate_api_key(request, deps)
    return await terminate_user(request, deps)
