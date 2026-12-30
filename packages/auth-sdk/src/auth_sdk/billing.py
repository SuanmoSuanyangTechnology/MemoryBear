"""计费服务身份。签发端和接收端共用固定的调用方向和权限范围。"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from uuid import UUID
from weakref import WeakValueDictionary

import httpx

from auth_sdk.token import TokenVerifier

TOKEN_PATH = "/internal/v1/billing-token"
TOKEN_TTL = 120
# ops 后台核账沿用无人工操作人的主体。
SUBJECTS = {"model-service": "model-service", "ops-service": str(UUID(int=0))}
TARGETS = {"model-service": "ops-service", "ops-service": "model-service"}
ENDPOINTS = {
    "ops-service": {
        "POST /internal/v1/credit/admission-check",
        "POST /internal/v1/credit/deduct",
        "POST /internal/v1/credit/deduct-batch",
    },
    "model-service": {
        "GET /internal/v1/billing/details",
        "GET /internal/v1/billing/summary",
    },
}


async def verify_billing_token(verifier: TokenVerifier, token: str, target: str) -> dict:
    """仅计费接口将 JWT 时间字段的类型或范围错误视作无效凭据。"""
    try:
        payload = await verifier.verify_jwt(token, expected_aud=target)
    except (TypeError, OverflowError) as exc:
        raise ValueError("invalid billing token") from exc
    caller = payload.get("iss")
    now = time.time()
    iat, exp = payload.get("iat"), payload.get("exp")
    if (
        payload.get("auth_type") != "billing_service"
        or caller != TARGETS[target]
        or payload.get("sub") != SUBJECTS[caller]
        or payload.get("aud") != target
        or payload.get("workspace_id") != ""
        or payload.get("roles") != []
        or payload.get("scopes")
        or "api_key_id" in payload
        or type(iat) is not int
        or type(exp) is not int
        or not iat <= now < exp
        or exp - iat > TOKEN_TTL
    ):
        raise ValueError("invalid billing service identity")
    UUID(str(payload.get("tenant_id")))
    UUID(str(payload.get("jti")))
    return payload


class BillingTokens:
    """一个实例固定一个调用方向，准入和扣款按租户共用短期令牌。"""

    def __init__(self, caller: str, base_url: str, credential: str) -> None:
        self.caller = caller
        self._credential = credential.strip()
        self._base_url = base_url
        self._client: httpx.AsyncClient | None = None
        self._cache: OrderedDict[UUID, tuple[float, str]] = OrderedDict()
        self._locks: WeakValueDictionary[UUID, asyncio.Lock] = WeakValueDictionary()

    @property
    def configured(self) -> bool:
        return bool(self._base_url and self._credential)

    async def get(self, tenant_id: UUID) -> str:
        if not self.configured:
            raise ValueError("missing billing service credentials")
        async with self._locks.setdefault(tenant_id, asyncio.Lock()):
            started = time.monotonic()
            expires, token = self._cache.get(tenant_id, (0, ""))
            if started < expires - TOKEN_TTL / 3:
                self._cache.move_to_end(tenant_id)
                return token
            if self._client is None:
                origin = httpx.URL(self._base_url)
                if (
                    not origin.host
                    or origin.scheme not in ("http", "https")
                    or origin.userinfo
                    or origin.query
                    or origin.fragment
                    or origin.path != "/"
                ):
                    raise ValueError("invalid billing identity origin")
                self._client = httpx.AsyncClient(
                    base_url=origin, timeout=3, trust_env=False, follow_redirects=False
                )
            try:
                response = await self._client.post(
                    TOKEN_PATH,
                    json={"tenant_id": str(tenant_id)},
                    headers={"Authorization": f"Bearer {self._credential}"},
                )
                response.raise_for_status()
            except httpx.HTTPError as exc:
                if (
                    isinstance(exc, httpx.TransportError)
                    or isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.is_server_error
                ):
                    # JWT 的 exp 只精确到秒，预留取整误差。
                    if time.monotonic() < expires - 1:
                        return token
                    raise ConnectionError("billing token unavailable") from exc
                raise ValueError("billing identity rejected") from exc
            data = response.json()
            if (
                not isinstance(data, dict)
                or data.get("expires_in") != TOKEN_TTL
                or not isinstance(data.get("access_token"), str)
                or not data["access_token"]
            ):
                raise ValueError("invalid billing token response")
            token = data["access_token"]
            self._cache[tenant_id] = (started + TOKEN_TTL, token)
            self._cache.move_to_end(tenant_id)
            if len(self._cache) > 1024:
                self._cache.popitem(last=False)
            return token

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
