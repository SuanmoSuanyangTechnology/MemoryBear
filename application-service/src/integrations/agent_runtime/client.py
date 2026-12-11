"""HTTP client for the agent runtime adapter's app chat plane.

The adapter owns the dsh control-plane session and streams normalized SSE
frames back (``message_delta`` / ``tool_call`` / ``tool_result`` /
``approval_required`` / ``turn_finished`` / ``error``). This client only moves
bytes and parses frames; translating them into the application service's chat
event contract is the chat service's job.

The adapter is reached over the east-west network in ``direct`` auth mode, so
identity travels as plain ``X-User-Id`` / ``X-Tenant-Id`` / ``X-Workspace-Id``
headers (same convention as the adapter's own upstream calls).
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import httpx
from error_core.messages import user_message

from ...config import AppServiceSettings, current_settings
from ...errors import BizCode, BusinessException
from ...i18n import get_default_locale

logger = logging.getLogger(__name__)


def _unavailable(detail: str) -> BusinessException:
    msg = user_message(BizCode.RUNTIME_UNAVAILABLE.value, get_default_locale()) or (
        "remote runtime unavailable"
    )
    return BusinessException(msg, BizCode.RUNTIME_UNAVAILABLE, {"detail": detail})


async def iter_sse_frames(
    lines: AsyncIterator[str],
) -> AsyncIterator[tuple[str | None, str]]:
    """Parse an SSE stream into ``(event_name, data_text)`` pairs.

    Comment lines (heartbeats) are skipped; frames without a ``data`` payload
    are dropped.
    """

    event_name: str | None = None
    data_lines: list[str] = []
    async for raw in lines:
        line = raw.rstrip("\r")
        if line == "":
            if data_lines:
                yield event_name, "\n".join(data_lines)
            event_name = None
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            event_name = value or None
        elif field == "data":
            data_lines.append(value)
    if data_lines:
        yield event_name, "\n".join(data_lines)


class AgentRuntimeClient:
    def __init__(
        self,
        base_url: str,
        *,
        connect_timeout: float,
        read_timeout: float,
        chat_read_timeout: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout
        self._chat_read_timeout = chat_read_timeout
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            timeout=self._timeout(read_timeout),
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=10),
            transport=transport,
            trust_env=False,
        )

    @classmethod
    def from_settings(cls, settings: AppServiceSettings) -> AgentRuntimeClient:
        return cls(
            settings.agent_runtime_base_url,
            connect_timeout=settings.agent_runtime_connect_timeout_seconds,
            read_timeout=settings.agent_runtime_read_timeout_seconds,
            chat_read_timeout=settings.agent_runtime_chat_read_timeout_seconds,
        )

    @classmethod
    def for_test(cls, base_url: str, transport: httpx.AsyncBaseTransport) -> AgentRuntimeClient:
        return cls(
            base_url,
            connect_timeout=5.0,
            read_timeout=30.0,
            chat_read_timeout=30.0,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------- app chat

    async def stream_app_chat(
        self,
        app_id: UUID | str,
        *,
        actor_id: UUID | str,
        tenant_id: UUID | str,
        workspace_id: UUID | str | None,
        payload: dict[str, Any],
    ) -> AsyncIterator[tuple[str | None, dict[str, Any]]]:
        """Open one app chat turn and yield ``(event, data)`` frames.

        Transport failures and non-2xx responses raise ``RUNTIME_UNAVAILABLE``;
        the stream ends when the adapter closes it (normally right after
        ``turn_finished``).
        """

        headers = self._identity_headers(actor_id, tenant_id, workspace_id)
        url = f"/internal/v1/agent-runtime/apps/{app_id}/chat"
        try:
            async with self._client.stream(
                "POST",
                url,
                json=payload,
                headers=headers,
                timeout=self._timeout(self._chat_read_timeout),
            ) as response:
                if response.status_code >= 300:
                    raw = await response.aread()
                    logger.warning(
                        "agent_runtime_chat_rejected app_id=%s status=%s body=%.400s",
                        app_id,
                        response.status_code,
                        raw.decode("utf-8", "replace"),
                    )
                    raise _unavailable(f"app chat rejected with HTTP {response.status_code}")
                async for event, data_text in iter_sse_frames(response.aiter_lines()):
                    try:
                        parsed = json.loads(data_text)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict):
                        yield event, parsed
        except httpx.TimeoutException as exc:
            logger.warning("agent_runtime_chat_timeout app_id=%s error=%s", app_id, exc)
            raise _unavailable("app chat timed out") from exc
        except httpx.RequestError as exc:
            logger.warning("agent_runtime_chat_failed app_id=%s error=%s", app_id, exc)
            raise _unavailable("app chat transport failed") from exc

    async def collect_app_chat(
        self,
        app_id: UUID | str,
        *,
        actor_id: UUID | str,
        tenant_id: UUID | str,
        workspace_id: UUID | str | None,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Aggregate one turn into a non-streamed result (builder test runs).

        Returns ``{final_answer, turn_status, error, usage, content,
        reasoning, tool_calls: [{tool_call_id, tool_name, arguments_json,
        output, is_error}]}``. A stream that ends without ``turn_finished``
        raises ``RUNTIME_UNAVAILABLE``.
        """

        result: dict[str, Any] = {
            "final_answer": "",
            "turn_status": "",
            "error": "",
            "usage": {},
            "content": "",
            "reasoning": "",
            "tool_calls": [],
        }
        pending: dict[str, dict[str, Any]] = {}
        async for event, data in self.stream_app_chat(
            app_id,
            actor_id=actor_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            payload=payload,
        ):
            if event == "message_delta":
                result["reasoning"] += str(data.get("reasoning_delta") or "")
                result["content"] += str(data.get("content_delta") or "")
            elif event == "tool_call":
                call_id = str(data.get("tool_call_id") or "")
                row = {
                    "tool_call_id": call_id,
                    "tool_name": str(data.get("tool_name") or ""),
                    "arguments_json": str(data.get("arguments_json") or ""),
                    "output": "",
                    "is_error": False,
                }
                pending[call_id] = row
                result["tool_calls"].append(row)
            elif event == "tool_result":
                call_id = str(data.get("tool_call_id") or "")
                row = pending.get(call_id)
                if row is not None:
                    row["output"] = str(data.get("output") or "")
                    row["is_error"] = bool(data.get("is_error"))
            elif event == "error":
                result["turn_status"] = "failed"
                result["error"] = str(data.get("error") or data.get("msg") or "")
                return result
            elif event == "turn_finished":
                result["turn_status"] = str(data.get("turn_status") or "failed")
                result["final_answer"] = str(data.get("final_answer") or "")
                result["error"] = str(data.get("error") or "")
                usage = data.get("usage")
                result["usage"] = usage if isinstance(usage, dict) else {}
                return result
        raise _unavailable("app chat stream ended without a final frame")

    # -------------------------------------------------------------- internal

    def _timeout(self, read: float) -> httpx.Timeout:
        return httpx.Timeout(connect=self._connect_timeout, read=read, write=30.0, pool=5.0)

    @staticmethod
    def _identity_headers(
        actor_id: UUID | str,
        tenant_id: UUID | str,
        workspace_id: UUID | str | None,
    ) -> dict[str, str]:
        headers = {
            "X-User-Id": str(actor_id),
            "X-Tenant-Id": str(tenant_id),
        }
        if workspace_id:
            headers["X-Workspace-Id"] = str(workspace_id)
        return headers


_client: AgentRuntimeClient | None = None


def get_agent_runtime_client() -> AgentRuntimeClient:
    global _client
    if _client is None:
        _client = AgentRuntimeClient.from_settings(current_settings())
    return _client


def set_agent_runtime_client(client: AgentRuntimeClient | None) -> None:
    """Swap the process-level client (tests inject a mock transport)."""

    global _client
    _client = client
