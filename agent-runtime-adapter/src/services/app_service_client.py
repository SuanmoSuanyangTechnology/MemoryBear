"""HTTP client for the application service dsh_agent contract.

The application service owns the app/release snapshot, resource allow-lists and
the builder review pipeline; the adapter only ever sees the composed runtime
bundle and proxies resource calls back with the original caller identity.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from ..config import AgentRuntimeSettings
from ..errors import BizCode, BusinessException
from .session_service import Principal

logger = logging.getLogger(__name__)


class AppServiceClient:
    def __init__(self, settings: AgentRuntimeSettings) -> None:
        self._client = httpx.AsyncClient(
            base_url=settings.agent_runtime_app_service_base_url.rstrip("/"),
            timeout=httpx.Timeout(
                settings.agent_runtime_app_service_timeout_s,
                connect=settings.agent_runtime_app_service_connect_timeout_s,
            ),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------- contracts

    async def get_runtime_bundle(
        self,
        principal: Principal,
        app_id: str,
        *,
        release_id: str | None,
        draft: bool,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if release_id:
            params["release_id"] = release_id
        if draft:
            params["draft"] = "1"
        data = await self._request(
            "GET",
            f"/internal/v1/dsh-agents/{app_id}/runtime-bundle",
            principal,
            params=params,
        )
        if not isinstance(data, dict):
            raise BusinessException(
                "application service returned a malformed runtime bundle",
                BizCode.RUNTIME_APP_CONFIG_INVALID,
            )
        return data

    async def execute_tool(
        self,
        principal: Principal,
        app_id: str,
        *,
        tool_id: str,
        parameters: dict[str, Any],
        conversation_id: str,
        release_key: str = "",
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/internal/v1/dsh-agents/{app_id}/resources/tools/execute",
            principal,
            json={
                "tool_id": tool_id,
                "parameters": parameters,
                "conversation_id": conversation_id,
            },
            extra_headers=_release_headers(release_key),
        )

    async def search_knowledge(
        self,
        principal: Principal,
        app_id: str,
        *,
        query: str,
        top_k: int | None,
        release_key: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"query": query}
        if top_k:
            payload["top_k"] = top_k
        return await self._request(
            "POST",
            f"/internal/v1/dsh-agents/{app_id}/resources/knowledge/search",
            principal,
            json=payload,
            extra_headers=_release_headers(release_key),
        )

    async def recall_memory(
        self,
        principal: Principal,
        app_id: str,
        *,
        query: str,
        limit: int | None,
        conversation_id: str,
        release_key: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"query": query, "conversation_id": conversation_id}
        if limit:
            payload["limit"] = limit
        return await self._request(
            "POST",
            f"/internal/v1/dsh-agents/{app_id}/resources/memory/recall",
            principal,
            json=payload,
            extra_headers=_release_headers(release_key),
        )

    async def ingest_memory(
        self,
        principal: Principal,
        app_id: str,
        *,
        messages: list[dict[str, str]],
        conversation_id: str,
        release_key: str = "",
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/internal/v1/dsh-agents/{app_id}/resources/memory/ingest",
            principal,
            json={"messages": messages, "conversation_id": conversation_id},
            extra_headers=_release_headers(release_key),
        )

    # ---------------------------------------------------------- builder plane

    async def call(
        self,
        principal: Principal,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Generic builder-plane proxy used by the MCP management tools."""

        return await self._request(method, path, principal, json=json, params=params)

    # -------------------------------------------------------------- internal

    async def _request(
        self,
        method: str,
        path: str,
        principal: Principal,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        headers = {
            "X-App-Actor-ID": principal.user_id,
            "X-App-Tenant-ID": principal.tenant_id,
        }
        if principal.workspace_id:
            headers["X-App-Workspace-ID"] = principal.workspace_id
        if extra_headers:
            headers.update(extra_headers)
        try:
            response = await self._client.request(
                method, path, json=json, params=params, headers=headers
            )
        except httpx.HTTPError as exc:
            raise BusinessException(
                f"application service unreachable: {exc}",
                BizCode.RUNTIME_UNAVAILABLE,
                cause=exc,
            ) from exc
        if response.status_code == 404:
            raise BusinessException(
                f"application resource not found: {_error_text(response)}",
                BizCode.RUNTIME_SESSION_NOT_FOUND,
            )
        if response.status_code >= 400:
            code, message = _error_fields(response)
            raise BusinessException(
                message or f"application service error {response.status_code}",
                _as_biz_code(code),
            )
        payload = _json_body(response)
        return _unwrap_envelope(payload)


def _release_headers(release_key: str) -> dict[str, str]:
    # ``draft`` or a release id; absent lets the service fall back to the
    # current release, else the draft.
    return {"X-App-Release-Key": release_key} if release_key else {}


def _json_body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise BusinessException(
            "application service returned malformed JSON",
            BizCode.RUNTIME_UNAVAILABLE,
            cause=exc,
        ) from exc


def _unwrap_envelope(payload: Any) -> Any:
    if not isinstance(payload, dict) or "code" not in payload:
        return payload
    code = payload.get("code")
    if code not in (0, 200, None):
        message = payload.get("error") or payload.get("msg") or "application service error"
        raise BusinessException(str(message), _as_biz_code(code))
    return payload.get("data")


def _error_fields(response: httpx.Response) -> tuple[Any, str]:
    try:
        payload = response.json()
    except ValueError:
        return None, response.text[:500]
    if not isinstance(payload, dict):
        return None, str(payload)[:500]
    return payload.get("code"), str(payload.get("error") or payload.get("msg") or "")


def _error_text(response: httpx.Response) -> str:
    _, message = _error_fields(response)
    return message or f"HTTP {response.status_code}"


def _as_biz_code(code: Any) -> BizCode | int:
    if isinstance(code, int):
        return code
    if isinstance(code, str) and code.isdigit():
        return int(code)
    return BizCode.RUNTIME_UNAVAILABLE


__all__ = ["AppServiceClient"]
