"""Remote runtime SSE frames -> normalized MemoryBear workbench frames.

The engine emits ``event: <EventType>`` frames carrying camelCase
``WorkerEvent`` payloads; the workbench contract is snake_case with Unix
millisecond timestamps (``event_at``) and the binding id injected as
``runtime_session_id``. Unknown event types are dropped.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass

from error_core.messages import user_message

from ..errors import BizCode
from ..i18n import get_default_locale

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
}

CP_STATUS_TO_SESSION_STATUS = {
    "IDLE": "idle",
    "RUNNING": "running",
    "WAITING_APPROVAL": "waiting_approval",
    "HIBERNATED": "hibernated",
    "FAILED": "failed",
}

FINISHED_STATUS_TO_TURN_STATUS = {
    "COMPLETED": "completed",
    "SUSPENDED_APPROVAL": "suspended_approval",
    "CANCELLED": "cancelled",
    "FAILED": "failed",
}

TURN_STATUS_TO_SESSION_STATUS = {
    "completed": "idle",
    "suspended_approval": "waiting_approval",
    "cancelled": "idle",
    "failed": "failed",
}


@dataclass(frozen=True)
class MappedFrame:
    event: str
    data: dict


def now_ms() -> int:
    return time.time_ns() // 1_000_000


async def iter_sse_frames(lines: AsyncIterator[str]) -> AsyncIterator[tuple[str | None, str]]:
    """Parse an SSE byte stream into ``(event_name, data)`` pairs.

    Comment lines (``: ping``) are returned with ``event_name == ":"`` so the
    caller can pass heartbeats through; blank data frames are skipped.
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
            yield ":", line[1:].lstrip(" ")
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


def map_frame(
    runtime_session_id: str, event_name: str | None, data_text: str
) -> MappedFrame | None:
    """Translate one engine frame; ``None`` means "drop"."""

    if event_name == ":":
        return MappedFrame(event=":", data={"comment": data_text})

    try:
        payload = json.loads(data_text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None

    kind = event_name or payload.get("eventType")
    timestamp = payload.get("timestamp")
    event_at = timestamp if isinstance(timestamp, int) and timestamp > 0 else now_ms()
    step_index = payload.get("stepIndex")

    if kind == "error":
        raw_error = payload.get("error") or payload.get("msg") or "runtime execution failed"
        return MappedFrame(
            event="error",
            data={
                "runtime_session_id": runtime_session_id,
                "code": BizCode.RUNTIME_UNAVAILABLE.value,
                "msg": user_message(
                    BizCode.RUNTIME_UNAVAILABLE.value, get_default_locale()
                ),
                "error": str(raw_error),
                "event_at": event_at,
            },
        )

    if kind == "thought":
        thought = payload.get("thought") or {}
        return MappedFrame(
            event="message_delta",
            data={
                "runtime_session_id": runtime_session_id,
                "step_index": step_index,
                "reasoning_delta": thought.get("reasoningDelta") or "",
                "content_delta": thought.get("contentDelta") or "",
                "event_at": event_at,
            },
        )

    if kind == "tool_call":
        call = payload.get("toolCall") or {}
        return MappedFrame(
            event="tool_call",
            data={
                "runtime_session_id": runtime_session_id,
                "step_index": step_index,
                "tool_call_id": call.get("toolCallId") or "",
                "tool_name": call.get("toolName") or "",
                "arguments_json": call.get("argumentsJson") or "",
                "event_at": event_at,
            },
        )

    if kind == "tool_result":
        result = payload.get("toolResult") or {}
        return MappedFrame(
            event="tool_result",
            data={
                "runtime_session_id": runtime_session_id,
                "step_index": step_index,
                "tool_call_id": result.get("toolCallId") or "",
                "tool_name": result.get("toolName") or "",
                "output": result.get("output") or "",
                "is_error": bool(result.get("isError")),
                "event_at": event_at,
            },
        )

    if kind == "approval_req":
        request = payload.get("approvalReq") or {}
        return MappedFrame(
            event="approval_required",
            data={
                "runtime_session_id": runtime_session_id,
                "step_index": step_index,
                "tool_call_id": request.get("toolCallId") or "",
                "tool_name": request.get("toolName") or "",
                "arguments_json": request.get("argumentsJson") or "",
                "risk_reason": request.get("riskReason") or "",
                "event_at": event_at,
            },
        )

    if kind == "finished":
        finished = payload.get("finished") or {}
        turn_status = FINISHED_STATUS_TO_TURN_STATUS.get(str(finished.get("status")), "failed")
        usage = finished.get("usage") or {}
        return MappedFrame(
            event="turn_finished",
            data={
                "runtime_session_id": runtime_session_id,
                "turn_status": turn_status,
                "final_answer": finished.get("finalAnswer") or "",
                "error": finished.get("errorMessage") or "",
                "usage": {
                    "prompt_tokens": usage.get("promptTokens") or 0,
                    "completion_tokens": usage.get("completionTokens") or 0,
                    "cached_tokens": usage.get("cachedTokens") or 0,
                },
                "event_at": event_at,
            },
        )

    return None


def encode_sse(frame: MappedFrame) -> str:
    if frame.event == ":":
        return f": {frame.data.get('comment', '')}\n\n"
    return f"event: {frame.event}\ndata: {json.dumps(frame.data, ensure_ascii=False)}\n\n"


def session_status_for_frame(frame: MappedFrame) -> str | None:
    """Map a terminal frame to the binding status; non-terminal frames return None."""

    if frame.event == "error":
        return "failed"
    if frame.event == "turn_finished":
        return TURN_STATUS_TO_SESSION_STATUS.get(str(frame.data.get("turn_status")))
    return None
