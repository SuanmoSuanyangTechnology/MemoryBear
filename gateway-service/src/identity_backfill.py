"""Snapshot backfill against identity's internal endpoints.

The gateway never reads the database: on a Redis snapshot miss (or Redis read
failure) it asks identity (credential authority) to rebuild the payload and
caches it locally. A 200 response carries the snapshot fields; identity failures
surface as exceptions and the SDK converts them to SnapshotUnavailable (503).
"""
from __future__ import annotations

import asyncio
from dataclasses import fields
from datetime import datetime
from urllib.parse import quote

import httpx
from auth_sdk.api_key import ApiKeyVerifier
from auth_sdk.schema import ApiKeyContext, UserSnapshot
from error_core import BizCode


class IdentityApiKeyBackfill:
    def __init__(self, verify_url: str, timeout_ms: int = 500,
                 client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(timeout=timeout_ms / 1000)
        self._verifier = ApiKeyVerifier(verify_url, client=self._client,
                                        timeout_ms=timeout_ms)

    async def __call__(
        self, api_key: str
    ) -> tuple[ApiKeyContext, datetime | None] | None:
        claims = await self._verifier.verify(api_key)
        if claims is None:
            return None
        expires_raw = claims.pop("expires_at", None)
        expires_at = datetime.fromisoformat(expires_raw) if expires_raw else None
        # Read-side tolerance: unknown fields added by identity must not turn a
        # valid key into a fail-closed 401.
        known = {f.name for f in fields(ApiKeyContext)}
        return ApiKeyContext(**{k: v for k, v in claims.items() if k in known}), expires_at

    async def aclose(self) -> None:
        await self._client.aclose()


class IdentityUserSnapshotBackfill:
    """User-snapshot rebuild against identity's DB-authoritative endpoint.

    Returns None only when identity explicitly confirms the user does not exist
    (404 + USER_SNAPSHOT_NOT_FOUND) — the SDK maps that to SnapshotNotFound
    (401). Every other failure raises: the SDK maps it to SnapshotUnavailable
    (503 retryable). A semaphore bounds identity/DB load when a Redis-wide
    outage makes every online user miss at once; saturated callers fail fast
    instead of piling up.
    """

    def __init__(self, url: str, timeout_ms: int = 500, max_concurrent: int = 64,
                 client: httpx.AsyncClient | None = None) -> None:
        self._url = url.rstrip("/")
        self._timeout = timeout_ms / 1000
        self._client = client or httpx.AsyncClient(timeout=self._timeout)
        self._sem = asyncio.Semaphore(max(1, max_concurrent))

    async def __call__(self, user_id: str) -> UserSnapshot | None:
        try:
            await asyncio.wait_for(self._sem.acquire(), timeout=self._timeout)
        except TimeoutError as exc:
            raise RuntimeError("user snapshot backfill queue saturated") from exc
        try:
            resp = await self._client.get(f"{self._url}/{quote(user_id, safe='')}")
        except httpx.HTTPError as exc:
            # httpx timeouts render as an empty string; keep the class name or
            # outage logs cannot distinguish read/pool/connect failures.
            raise RuntimeError(
                f"identity user-snapshot unavailable: {type(exc).__name__}: {exc}") from exc
        finally:
            self._sem.release()
        if resp.status_code == 200:
            try:
                payload = resp.json()
            except ValueError as exc:
                raise RuntimeError(
                    f"identity non-json user snapshot: {exc}") from exc
            # Read-side tolerance: unknown fields added by identity must not
            # turn a valid user into a fail-closed rejection.
            known = {f.name for f in fields(UserSnapshot)}
            data = {k: v for k, v in payload.items() if k in known}
            tib = data.get("token_invalidated_before")
            if tib is not None:
                data["token_invalidated_before"] = datetime.fromisoformat(tib)
            data["roles"] = tuple(data.get("roles") or ())
            return UserSnapshot(**data)
        if resp.status_code == 404:
            try:
                code = resp.json().get("code")
            except (ValueError, AttributeError):
                code = None
            if code == int(BizCode.USER_SNAPSHOT_NOT_FOUND):
                return None
        raise RuntimeError(f"identity status {resp.status_code}")

    async def aclose(self) -> None:
        await self._client.aclose()
