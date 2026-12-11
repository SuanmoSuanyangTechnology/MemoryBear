"""App chat and builder-plane routes (application service / console callers)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ...errors import BizCode, BusinessException
from ...services.event_mapper import SSE_HEADERS
from ..dependencies import PrincipalDep, RuntimeDep
from ..schemas.app_schema import AppChatRequest, CreateBuilderSessionRequest
from ..schemas.common import success

router = APIRouter(prefix="/agent-runtime", tags=["Agent Runtime Apps"])

_BUILDER_ACTIONS: dict[str, tuple[str, str]] = {
    "evaluate": ("POST", "/evaluations"),
    "submit_review": ("POST", "/review/submit"),
    "approve": ("POST", "/review/approve"),
    "reject": ("POST", "/review/reject"),
}


class ReviewDecisionRequest(BaseModel):
    notes: str = Field(default="", max_length=4000)


@router.post("/apps/{app_id}/chat")
async def app_chat(
    app_id: str,
    body: AppChatRequest,
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> StreamingResponse:
    attachments = [
        {
            "name": item.file_name,
            "mediaType": item.media_type,
            "dataBase64": item.data_base64,
        }
        for item in body.attachments
    ]
    row, upstream = await runtime.app_sessions.open_app_chat(
        principal,
        app_id,
        message=body.message,
        conversation_id=body.conversation_id,
        release_id=body.release_id,
        draft=body.draft,
        end_user_id=body.end_user_id,
        title=body.title,
        attachments=attachments,
    )
    return StreamingResponse(
        runtime.sessions.iter_turn_events(row, upstream),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.post("/builder/sessions")
async def create_builder_session(
    body: CreateBuilderSessionRequest,
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> dict[str, Any]:
    data = await runtime.app_sessions.create_builder_session(
        principal,
        model_config_id=body.model_config_id,
        title=body.title,
    )
    return success(data)


@router.post("/builder/apps/{app_id}/{action}")
async def builder_action(
    app_id: str,
    action: str,
    body: ReviewDecisionRequest,
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> dict[str, Any]:
    mapped = _BUILDER_ACTIONS.get(action)
    if mapped is None:
        raise BusinessException(
            f"unsupported builder action: {action}", BizCode.INVALID_PARAMETER
        )
    method, suffix = mapped
    data = await runtime.apps.call(
        principal,
        method,
        f"/internal/v1/dsh-agents/{app_id}{suffix}",
        json={"notes": body.notes},
    )
    return success(data)


__all__ = ["router"]
