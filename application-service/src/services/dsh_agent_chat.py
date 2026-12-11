"""dsh_agent chat leg: adapter SSE frames -> MemoryBear chat contract.

The agent runtime adapter speaks a normalized frame dialect
(``message_delta`` / ``tool_call`` / ``tool_result`` / ``approval_required`` /
``turn_finished`` / ``error``). This module translates one app chat turn into
the application service's chat events (``start`` / ``reasoning`` / ``message``
/ ``tool_start`` / ``tool_end`` / ``tool_error`` / ``end`` / ``error``).

The dsh engine owns the trajectory; the application service only persists the
message pair and a light agent-execution row, mirroring the LangGraph legs so
conversation history reads the same for both engines. Memory reads/writes for
dsh agents flow through the resource bridge (``mb_recall_memory`` /
``mb_ingest_memory``), so the batch persistence here does not enqueue the AS
memory pipeline.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from observability_core.trace import get_trace_id

from ..errors import BizCode, BusinessException
from ..i18n import get_current_locale
from ..integrations.agent_runtime import get_agent_runtime_client
from ..memory.retrieval_trace.tool_steps import (
    ToolStepCollector,
    apply_text_event,
    apply_tool_event,
    merge_tool_steps,
)
from ..utils.datetime_utils import utcnow_naive
from .batch_persist_queue import BatchPersistQueue, PersistTask
from .chat_context import StreamResult
from .chat_errors import error_frame, error_payload, legacy_end_error_frame

if TYPE_CHECKING:
    from .chat_use_case import ChatPreparation

logger = logging.getLogger(__name__)

_APPROVAL_UNSUPPORTED = "dsh_agent 应用的工具审批暂不支持在线处理"


def _normalize_usage(usage: dict[str, Any] | None) -> dict[str, int]:
    raw = usage if isinstance(usage, dict) else {}
    prompt = int(raw.get("prompt_tokens") or 0)
    completion = int(raw.get("completion_tokens") or 0)
    cached = int(raw.get("cached_tokens") or 0)
    normalized = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    if cached:
        normalized["cached_tokens"] = cached
    return normalized


def _adapter_payload(prep: ChatPreparation) -> dict[str, Any]:
    return {
        "message": prep.payload.message,
        "conversation_id": str(prep.conversation_id),
        "release_id": str(prep.release_id),
        "draft": False,
        "end_user_id": prep.end_user_id,
        "title": f"应用会话 {prep.app_id}",
        "attachments": [],
    }


async def _persist_turn(
    prep: ChatPreparation,
    *,
    message_id: uuid.UUID,
    user_message_id: uuid.UUID,
    message: str,
    full_content: str,
    full_reasoning: str,
    usage: dict[str, Any] | None,
    tool_steps: ToolStepCollector,
    start_time: float,
) -> None:
    normalized = _normalize_usage(usage)
    result = StreamResult()
    result.message_id = message_id
    result.user_message_id = user_message_id
    result.full_content = full_content
    result.full_reasoning = full_reasoning
    result.total_tokens = normalized["total_tokens"]
    assistant_meta: dict[str, Any] = {
        "provider": "dsh",
        "usage": normalized,
        "reasoning_content": full_reasoning or None,
    }
    result.assistant_meta = merge_tool_steps(assistant_meta, tool_steps)

    await BatchPersistQueue.enqueue(PersistTask(
        task_type="save_messages",
        args={
            "conversation_id": str(prep.conversation_id),
            "user_message_id_override": user_message_id,
            "user_message_content": message,
            "files_meta": [],
            "should_memorize": False,
            "result": result,
        },
    ))
    await BatchPersistQueue.enqueue(PersistTask(
        task_type="save_agent_execution",
        args={
            "app_id": str(prep.app_id),
            "conversation_id": str(prep.conversation_id),
            "message_id": str(message_id),
            "agent_config_id": None,
            "release_id": str(prep.release_id),
            "steps": [],
            "status": "completed",
            "started_at_ts": start_time,
            "elapsed_time": time.time() - start_time,
            "token_usage": normalized,
            "meta_data": {"provider": "dsh"},
        },
    ))


async def _persist_failed_turn(
    prep: ChatPreparation,
    *,
    message_id: uuid.UUID,
    user_message_id: uuid.UUID,
    message: str,
    display_error: str,
    detail: str,
    start_time: float,
) -> None:
    try:
        await BatchPersistQueue.enqueue(PersistTask(
            task_type="save_failed_message",
            args={
                "conversation_id": str(prep.conversation_id),
                "user_message_id": str(user_message_id),
                "message_id": str(message_id),
                "user_message_content": message,
                "files_meta": [],
                "error_message": display_error,
                "error_detail": detail[:2000],
                "started_at": utcnow_naive(),
                "finished_at": utcnow_naive(),
            },
        ))
    except Exception:  # noqa: BLE001 - persistence must not mask the stream error
        logger.exception("dsh failed-turn persistence failed app_id=%s", prep.app_id)
    try:
        await BatchPersistQueue.enqueue(PersistTask(
            task_type="save_agent_execution",
            args={
                "app_id": str(prep.app_id),
                "conversation_id": str(prep.conversation_id),
                "message_id": None,
                "agent_config_id": None,
                "release_id": str(prep.release_id),
                "steps": [],
                "status": "failed",
                "started_at_ts": start_time,
                "elapsed_time": time.time() - start_time,
                "error_message": detail[:2000],
                "meta_data": {"provider": "dsh"},
            },
        ))
    except Exception:  # noqa: BLE001
        logger.exception("dsh failed-execution persistence failed app_id=%s", prep.app_id)


def _frame(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def stream_dsh_chat(prep: ChatPreparation) -> AsyncIterator[str]:
    """Translate one adapter turn into the MemoryBear SSE chat contract."""

    if prep.tenant_id is None:
        raise BusinessException(
            "workspace tenant not resolved", BizCode.RUNTIME_APP_CONFIG_INVALID
        )

    payload = prep.payload
    message = payload.message or ""
    start_time = time.time()
    message_id = uuid.uuid4()
    user_message_id = uuid.uuid4()
    tool_steps = ToolStepCollector()

    yield _frame("start", {
        "conversation_id": str(prep.conversation_id),
        "message_id": str(message_id),
        "user_message_id": str(user_message_id),
    })

    full_content = ""
    full_reasoning = ""
    usage: dict[str, Any] = {}
    turn_status = ""
    error_text = ""

    try:
        async for event, data in get_agent_runtime_client().stream_app_chat(
            prep.app_id,
            actor_id=prep.end_user_id,
            tenant_id=prep.tenant_id,
            workspace_id=prep.workspace_id,
            payload=_adapter_payload(prep),
        ):
            if event == "message_delta":
                reasoning_delta = str(data.get("reasoning_delta") or "")
                content_delta = str(data.get("content_delta") or "")
                if reasoning_delta:
                    full_reasoning += reasoning_delta
                    yield _frame("reasoning", {"content": reasoning_delta})
                if content_delta:
                    full_content += content_delta
                    yield _frame(
                        "message", apply_text_event(tool_steps, {"content": content_delta})
                    )
            elif event == "tool_call":
                call_id = str(data.get("tool_call_id") or "")
                tool_name = str(data.get("tool_name") or "")
                input_value = _parse_arguments(data.get("arguments_json"))
                yield _frame("tool_start", apply_tool_event(tool_steps, "tool_start", {
                    "step_id": call_id,
                    "name": tool_name,
                    "input": input_value,
                }))
            elif event == "tool_result":
                call_id = str(data.get("tool_call_id") or "")
                tool_name = str(data.get("tool_name") or "")
                if bool(data.get("is_error")):
                    yield _frame("tool_error", apply_tool_event(tool_steps, "tool_error", {
                        "step_id": call_id,
                        "name": tool_name,
                        "error": str(data.get("output") or ""),
                    }))
                else:
                    yield _frame("tool_end", apply_tool_event(tool_steps, "tool_end", {
                        "step_id": call_id,
                        "name": tool_name,
                        "output": data.get("output"),
                    }))
            elif event == "approval_required":
                logger.warning(
                    "dsh chat hit approval_required app_id=%s tool=%s",
                    prep.app_id,
                    data.get("tool_name"),
                )
            elif event == "turn_finished":
                turn_status = str(data.get("turn_status") or "")
                error_text = str(data.get("error") or "")
                usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                final_answer = str(data.get("final_answer") or "")
                if not full_content and final_answer:
                    full_content = final_answer
                break
            elif event == "error":
                turn_status = "failed"
                error_text = str(data.get("error") or data.get("msg") or "")
                break

        if turn_status == "suspended_approval":
            raise BusinessException(_APPROVAL_UNSUPPORTED, BizCode.RUNTIME_STATE_CONFLICT)
        if turn_status != "completed":
            raise BusinessException(
                error_text or "dsh 运行时本轮执行未完成", BizCode.RUNTIME_UNAVAILABLE
            )

        normalized_usage = _normalize_usage(usage)
        await _persist_turn(
            prep,
            message_id=message_id,
            user_message_id=user_message_id,
            message=message,
            full_content=full_content,
            full_reasoning=full_reasoning,
            usage=usage,
            tool_steps=tool_steps,
            start_time=start_time,
        )
        yield _frame("end", {
            "elapsed_time": time.time() - start_time,
            "message_length": len(full_content),
            "error": None,
            "usage": normalized_usage,
            "last_seq": tool_steps.last_seq(),
            "last_message": tool_steps.last_message(),
        })
    except (GeneratorExit, asyncio.CancelledError):
        raise
    except Exception as exc:  # noqa: BLE001 - the stream must end with an error frame
        logger.error("dsh chat failed app_id=%s error=%s", prep.app_id, exc, exc_info=True)
        error_detail = error_payload(
            exc, locale=get_current_locale(), trace_id=get_trace_id()
        )
        await _persist_failed_turn(
            prep,
            message_id=message_id,
            user_message_id=user_message_id,
            message=message,
            display_error=error_detail["msg"],
            detail=str(exc),
            start_time=start_time,
        )
        yield error_frame(error_detail)
        yield legacy_end_error_frame(error_detail)


async def complete_dsh_chat(prep: ChatPreparation) -> dict[str, Any]:
    """Aggregate one adapter turn into the non-streaming chat result."""

    if prep.tenant_id is None:
        raise BusinessException(
            "workspace tenant not resolved", BizCode.RUNTIME_APP_CONFIG_INVALID
        )

    payload = prep.payload
    message = payload.message or ""
    start_time = time.time()
    message_id = uuid.uuid4()
    user_message_id = uuid.uuid4()

    try:
        outcome = await get_agent_runtime_client().collect_app_chat(
            prep.app_id,
            actor_id=prep.end_user_id,
            tenant_id=prep.tenant_id,
            workspace_id=prep.workspace_id,
            payload=_adapter_payload(prep),
        )
    except BusinessException as exc:
        await _persist_failed_turn(
            prep,
            message_id=message_id,
            user_message_id=user_message_id,
            message=message,
            display_error=str(exc.message),
            detail=str(exc),
            start_time=start_time,
        )
        raise

    turn_status = str(outcome.get("turn_status") or "")
    error_text = str(outcome.get("error") or "")
    if turn_status == "suspended_approval":
        exc = BusinessException(_APPROVAL_UNSUPPORTED, BizCode.RUNTIME_STATE_CONFLICT)
        await _persist_failed_turn(
            prep,
            message_id=message_id,
            user_message_id=user_message_id,
            message=message,
            display_error=str(exc.message),
            detail=_APPROVAL_UNSUPPORTED,
            start_time=start_time,
        )
        raise exc
    if turn_status != "completed":
        exc = BusinessException(
            error_text or "dsh 运行时本轮执行未完成", BizCode.RUNTIME_UNAVAILABLE
        )
        await _persist_failed_turn(
            prep,
            message_id=message_id,
            user_message_id=user_message_id,
            message=message,
            display_error=str(exc.message),
            detail=error_text or str(exc),
            start_time=start_time,
        )
        raise exc

    content = str(outcome.get("content") or "") or str(outcome.get("final_answer") or "")
    reasoning = str(outcome.get("reasoning") or "")
    usage = outcome.get("usage") if isinstance(outcome.get("usage"), dict) else {}

    await _persist_turn(
        prep,
        message_id=message_id,
        user_message_id=user_message_id,
        message=message,
        full_content=content,
        full_reasoning=reasoning,
        usage=usage,
        tool_steps=ToolStepCollector(),
        start_time=start_time,
    )

    return {
        "conversation_id": str(prep.conversation_id),
        "message_id": str(message_id),
        "user_message_id": str(user_message_id),
        "message": content,
        "reasoning_content": reasoning or None,
        "usage": _normalize_usage(usage),
        "elapsed_time": time.time() - start_time,
        "suggested_questions": [],
        "citations": [],
        "audio_url": None,
        "audio_status": None,
    }


def _parse_arguments(raw: Any) -> Any:
    if isinstance(raw, str) and raw:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    return raw


__all__ = ["complete_dsh_chat", "stream_dsh_chat"]
