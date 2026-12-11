"""Workbench session routes (binding CRUD + turn flows)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse

from ...services.event_mapper import SSE_HEADERS
from ..dependencies import PrincipalDep, RuntimeDep
from ..schemas.common import success
from ..schemas.session_schema import (
    ApproveRequest,
    ChatRequest,
    CreateSessionRequest,
    RenameSessionRequest,
)

router = APIRouter(prefix="/agent-runtime/sessions", tags=["Agent Runtime Sessions"])


@router.post("")
async def create_session(
    body: CreateSessionRequest,
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> dict[str, Any]:
    data = await runtime.sessions.create(
        principal,
        title=body.title,
        model_config_id=body.model_config_id,
        target_type=body.target_type,
        require_approval_tools=body.require_approval_tools,
    )
    return success(data)


@router.get("")
async def list_sessions(
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> dict[str, Any]:
    items = await runtime.sessions.list_sessions(principal)
    return success({"items": items})


@router.get("/{runtime_session_id}")
async def get_session(
    runtime_session_id: str,
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> dict[str, Any]:
    data = await runtime.sessions.get(principal, runtime_session_id)
    return success(data)


@router.patch("/{runtime_session_id}")
async def rename_session(
    runtime_session_id: str,
    body: RenameSessionRequest,
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> dict[str, Any]:
    data = await runtime.sessions.rename(principal, runtime_session_id, body.title)
    return success(data)


@router.delete("/{runtime_session_id}")
async def delete_session(
    runtime_session_id: str,
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> dict[str, Any]:
    await runtime.sessions.delete(principal, runtime_session_id)
    return success({"deleted": True})


@router.post("/{runtime_session_id}/chat")
async def chat(
    runtime_session_id: str,
    body: ChatRequest,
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
    row, upstream = await runtime.sessions.open_chat(
        principal,
        runtime_session_id,
        prompt=body.prompt,
        attachments=attachments,
    )
    return StreamingResponse(
        runtime.sessions.iter_turn_events(row, upstream),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.post("/{runtime_session_id}/approve")
async def approve(
    runtime_session_id: str,
    body: ApproveRequest,
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> StreamingResponse:
    row, upstream = await runtime.sessions.open_approve(
        principal,
        runtime_session_id,
        approved=body.approved,
        feedback=body.feedback,
    )
    return StreamingResponse(
        runtime.sessions.iter_turn_events(row, upstream),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.post("/{runtime_session_id}/cancel")
async def cancel(
    runtime_session_id: str,
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> dict[str, Any]:
    data = await runtime.sessions.cancel(principal, runtime_session_id)
    return success(data)


@router.post("/{runtime_session_id}/hibernate")
async def hibernate(
    runtime_session_id: str,
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> dict[str, Any]:
    data = await runtime.sessions.hibernate(principal, runtime_session_id)
    return success(data)


@router.post("/{runtime_session_id}/wake")
async def wake(
    runtime_session_id: str,
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> dict[str, Any]:
    data = await runtime.sessions.wake(principal, runtime_session_id)
    return success(data)


@router.get("/{runtime_session_id}/events")
async def events(
    runtime_session_id: str,
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> StreamingResponse:
    row, upstream = await runtime.sessions.open_events(principal, runtime_session_id)
    return StreamingResponse(
        runtime.sessions.iter_event_frames(row, upstream),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.get("/{runtime_session_id}/files", response_model=None)
async def session_files(
    runtime_session_id: str,
    principal: PrincipalDep,
    runtime: RuntimeDep,
    path: str | None = Query(default=None),
    raw: bool = Query(default=False),
    download: bool = Query(default=False),
) -> dict[str, Any] | StreamingResponse:
    if not path:
        data = await runtime.sessions.list_files(principal, runtime_session_id)
        return success(data)
    if raw or download:
        upstream = await runtime.sessions.open_file(
            principal, runtime_session_id, path, download=download
        )
        headers: dict[str, str] = {}
        disposition = upstream.headers.get("content-disposition")
        if disposition:
            headers["Content-Disposition"] = disposition
        return StreamingResponse(
            _relay_bytes(upstream),
            media_type=upstream.headers.get("content-type") or "application/octet-stream",
            headers=headers,
        )
    data = await runtime.sessions.read_file(principal, runtime_session_id, path)
    return success(data)


async def _relay_bytes(upstream: httpx.Response) -> AsyncIterator[bytes]:
    try:
        async for chunk in upstream.aiter_raw():
            yield chunk
    finally:
        await upstream.aclose()


__all__ = ["router"]
