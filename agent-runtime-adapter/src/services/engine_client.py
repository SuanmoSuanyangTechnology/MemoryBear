"""HTTP/SSE client for the remote runtime control plane.

All control-plane quirks (status codes, JSON envelope differences) are
translated here so upper layers only see business exceptions.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from ..config import AgentRuntimeSettings
from ..errors import BizCode, BusinessException

logger = logging.getLogger(__name__)


class EngineSessionMissing(Exception):
    """The engine no longer knows the session (control plane restart or eviction)."""


class EngineClient:
    """Owns the control-plane connections for one process."""

    def __init__(self, settings: AgentRuntimeSettings) -> None:
        base_url = settings.agent_runtime_cp_base_url.rstrip("/")
        connect_timeout = settings.agent_runtime_cp_connect_timeout_s
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(settings.agent_runtime_cp_timeout_s, connect=connect_timeout),
        )
        self._stream_client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(None, connect=connect_timeout, read=None),
        )

    async def aclose(self) -> None:
        await self._client.aclose()
        await self._stream_client.aclose()

    async def _json(self, method: str, path: str, payload: Any = None) -> Any:
        try:
            response = await self._client.request(method, path, json=payload)
        except httpx.HTTPError as exc:
            raise BusinessException(
                f"remote runtime unreachable: {exc}",
                BizCode.RUNTIME_UNAVAILABLE,
                cause=exc,
            ) from exc
        if response.status_code == 404:
            raise EngineSessionMissing(path)
        if response.status_code in (400, 409):
            raise BusinessException(
                f"remote runtime rejected the operation: {_error_text(response)}",
                BizCode.RUNTIME_STATE_CONFLICT,
            )
        if response.status_code >= 400:
            raise BusinessException(
                f"remote runtime error {response.status_code}: {_error_text(response)}",
                BizCode.RUNTIME_UNAVAILABLE,
            )
        return _json_body(response)

    async def health(self) -> bool:
        try:
            response = await self._client.get("/api/v1/health")
        except httpx.HTTPError:
            return False
        return response.status_code < 400

    async def create_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._json("POST", "/api/v1/sessions", payload)

    async def get_session(self, engine_session_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/v1/sessions/{engine_session_id}")

    async def delete_session(self, engine_session_id: str) -> None:
        await self._json("DELETE", f"/api/v1/sessions/{engine_session_id}")

    async def update_model(
        self, engine_session_id: str, model_config: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._json(
            "POST", f"/api/v1/sessions/{engine_session_id}/model", model_config
        )

    async def update_runtime(
        self, engine_session_id: str, runtime: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._json(
            "PATCH", f"/api/v1/sessions/{engine_session_id}/runtime", runtime
        )

    async def hibernate(self, engine_session_id: str) -> dict[str, Any]:
        return await self._json("POST", f"/api/v1/sessions/{engine_session_id}/hibernate")

    async def wake(self, engine_session_id: str) -> dict[str, Any]:
        return await self._json("POST", f"/api/v1/sessions/{engine_session_id}/wake")

    async def cancel(self, engine_session_id: str) -> dict[str, Any]:
        return await self._json("POST", f"/api/v1/sessions/{engine_session_id}/cancel")

    async def list_files(self, engine_session_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/v1/sessions/{engine_session_id}/files")

    async def read_file(self, engine_session_id: str, path: str) -> dict[str, Any]:
        return await self._json_with_params(
            f"/api/v1/sessions/{engine_session_id}/files", {"path": path}
        )

    async def _json_with_params(self, path: str, params: dict[str, Any]) -> Any:
        try:
            response = await self._client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise BusinessException(
                f"remote runtime unreachable: {exc}",
                BizCode.RUNTIME_UNAVAILABLE,
                cause=exc,
            ) from exc
        if response.status_code == 404:
            raise EngineSessionMissing(path)
        if response.status_code >= 400:
            raise BusinessException(
                f"remote runtime error {response.status_code}: {_error_text(response)}",
                BizCode.RUNTIME_UNAVAILABLE,
            )
        return _json_body(response)

    async def open_stream(
        self, method: str, path: str, payload: Any = None
    ) -> httpx.Response:
        """Send a request and return a streaming response (SSE or raw bytes)."""

        request = self._stream_client.build_request(method, path, json=payload)
        try:
            response = await self._stream_client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise BusinessException(
                f"remote runtime unreachable: {exc}",
                BizCode.RUNTIME_UNAVAILABLE,
                cause=exc,
            ) from exc
        if response.status_code == 404:
            await response.aclose()
            raise EngineSessionMissing(path)
        if response.status_code in (400, 409):
            body = await _drain(response)
            raise BusinessException(
                f"remote runtime rejected the operation: {body}",
                BizCode.RUNTIME_STATE_CONFLICT,
            )
        if response.status_code >= 400:
            body = await _drain(response)
            raise BusinessException(
                f"remote runtime error {response.status_code}: {body}",
                BizCode.RUNTIME_UNAVAILABLE,
            )
        return response

    async def open_chat(self, engine_session_id: str, payload: dict[str, Any]) -> httpx.Response:
        return await self.open_stream(
            "POST", f"/api/v1/sessions/{engine_session_id}/chat", payload
        )

    async def open_approve(
        self, engine_session_id: str, payload: dict[str, Any]
    ) -> httpx.Response:
        return await self.open_stream(
            "POST", f"/api/v1/sessions/{engine_session_id}/approve", payload
        )

    async def open_events(self, engine_session_id: str) -> httpx.Response:
        response = await self.open_stream("GET", f"/api/v1/sessions/{engine_session_id}/events")
        return response

    async def open_file(
        self, engine_session_id: str, path: str, *, download: bool
    ) -> httpx.Response:
        params = {"path": path, "download": "1"} if download else {"path": path, "raw": "1"}
        query = httpx.QueryParams(params)
        return await self.open_stream(
            "GET", f"/api/v1/sessions/{engine_session_id}/files?{query}"
        )


def _json_body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise BusinessException(
            "remote runtime returned malformed JSON",
            BizCode.RUNTIME_UNAVAILABLE,
            cause=exc,
        ) from exc


def _error_text(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:500]
    if isinstance(payload, dict) and payload.get("error"):
        return str(payload["error"])
    return response.text[:500]


async def _drain(response: httpx.Response) -> str:
    try:
        body = await response.aread()
    finally:
        await response.aclose()
    text = body.decode("utf-8", errors="replace")
    if not text:
        return f"HTTP {response.status_code}"
    try:
        payload = json.loads(text)
        if isinstance(payload, dict) and payload.get("error"):
            return str(payload["error"])
    except ValueError:
        pass
    return text[:500]
