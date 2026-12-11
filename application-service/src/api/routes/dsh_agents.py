"""dsh_agent runtime and builder-plane routes.

Runtime plane (async): the agent runtime adapter pulls the composed runtime
bundle for a session and proxies the resource-bridge MCP calls back here. The
resource routes resolve the session snapshot from ``X-App-Release-Key``
(``draft`` or a release id; absent falls back to the current release, else the
draft) and reject ids outside that snapshot.

Builder plane (sync): the in-product creation assistant's management endpoints.
Drafts always carry the review gate; approval publishes through
``AppService.publish(skip_review_gate=True)`` after the evaluation check.

Both planes are internal east-west contracts: identity arrives as the injected
``X-App-*`` headers, responses use the standard ``{code,msg,data,error,time}``
envelope.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ...errors import BizCode, BusinessException
from ...services.dsh_agent_service import DshAgentRuntimeService, DshBuilderService
from ..dependencies import Principal, get_async_db, get_principal, get_sync_db
from ..schemas.common import success

router = APIRouter(prefix="/dsh-agents", tags=["DSH Agents"])

AsyncDb = Annotated[AsyncSession, Depends(get_async_db)]
SyncDb = Annotated[Session, Depends(get_sync_db)]
Caller = Annotated[Principal, Depends(get_principal)]
ReleaseKey = Annotated[str | None, Header(alias="X-App-Release-Key")]


class DshDraftCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    type: str = Field(default="dsh_agent")
    description: str | None = None
    icon: str | None = None


class DshDraftConfigUpdateRequest(BaseModel):
    """Partial update: only fields present in the body are applied."""

    system_prompt: str | None = None
    model_config_id: str | None = None
    tool_ids: list[str] | None = None
    skill_ids: list[str] | None = None
    kb_ids: list[str] | None = None
    memory_enabled: bool | None = None


class DshTestRunRequest(BaseModel):
    message: str = Field(..., min_length=1)


class DshReviewActionRequest(BaseModel):
    notes: str | None = None


class DshToolExecuteRequest(BaseModel):
    tool_id: str = Field(..., min_length=1)
    parameters: dict[str, Any] = Field(default_factory=dict)
    conversation_id: str | None = None


class DshKnowledgeSearchRequest(BaseModel):
    query: str = Field(..., min_length=1)
    top_k: int | None = Field(default=None, ge=1, le=50)


class DshMemoryRecallRequest(BaseModel):
    query: str = Field(..., min_length=1)
    limit: int | None = Field(default=None, ge=1, le=50)
    conversation_id: str | None = None


class DshMemoryMessage(BaseModel):
    role: str
    content: str


class DshMemoryIngestRequest(BaseModel):
    messages: list[DshMemoryMessage] = Field(default_factory=list)
    conversation_id: str | None = None


# ==================== Runtime plane (async) ====================


@router.get("/{app_id}/runtime-bundle", summary="获取 dsh_agent 运行时 bundle")
async def get_runtime_bundle(
    app_id: str,
    db: AsyncDb,
    principal: Caller,
    release_id: str | None = Query(default=None),
    draft: bool = Query(default=False),
):
    data = await DshAgentRuntimeService(db).build_runtime_bundle(
        principal, app_id, release_id=release_id, draft=draft
    )
    return success(data=data)


@router.post("/{app_id}/resources/tools/execute", summary="代理执行应用工具")
async def execute_tool(
    app_id: str,
    payload: DshToolExecuteRequest,
    db: AsyncDb,
    principal: Caller,
    release_key: ReleaseKey = None,
):
    data = await DshAgentRuntimeService(db).execute_tool(
        principal,
        app_id,
        release_key=release_key,
        tool_id=payload.tool_id,
        parameters=payload.parameters,
        conversation_id=payload.conversation_id,
    )
    return success(data=data)


@router.post("/{app_id}/resources/knowledge/search", summary="代理知识库检索")
async def search_knowledge(
    app_id: str,
    payload: DshKnowledgeSearchRequest,
    db: AsyncDb,
    principal: Caller,
    release_key: ReleaseKey = None,
):
    data = await DshAgentRuntimeService(db).search_knowledge(
        principal,
        app_id,
        release_key=release_key,
        query=payload.query,
        top_k=payload.top_k,
    )
    return success(data=data)


@router.post("/{app_id}/resources/memory/recall", summary="代理记忆召回")
async def recall_memory(
    app_id: str,
    payload: DshMemoryRecallRequest,
    db: AsyncDb,
    principal: Caller,
    release_key: ReleaseKey = None,
):
    data = await DshAgentRuntimeService(db).recall_memory(
        principal,
        app_id,
        release_key=release_key,
        query=payload.query,
        limit=payload.limit,
        conversation_id=payload.conversation_id,
    )
    return success(data=data)


@router.post("/{app_id}/resources/memory/ingest", summary="代理记忆写入")
async def ingest_memory(
    app_id: str,
    payload: DshMemoryIngestRequest,
    db: AsyncDb,
    principal: Caller,
    release_key: ReleaseKey = None,
):
    data = await DshAgentRuntimeService(db).ingest_memory(
        principal,
        app_id,
        release_key=release_key,
        messages=[item.model_dump() for item in payload.messages],
        conversation_id=payload.conversation_id,
    )
    return success(data=data)


# ==================== Builder plane (sync) ====================


@router.post("/drafts", summary="创建 dsh_agent 草稿应用")
def create_draft(
    payload: DshDraftCreateRequest,
    db: SyncDb,
    principal: Caller,
):
    if payload.type != "dsh_agent":
        raise BusinessException(
            "builder plane only creates dsh_agent applications",
            BizCode.INVALID_PARAMETER,
        )
    data = DshBuilderService(db).create_draft(
        principal,
        name=payload.name,
        description=payload.description,
        icon=payload.icon,
    )
    return success(data=data)


@router.put("/{app_id}/draft-config", summary="更新草稿配置（部分字段）")
def update_draft_config(
    app_id: str,
    payload: DshDraftConfigUpdateRequest,
    db: SyncDb,
    principal: Caller,
):
    changes = {
        key: getattr(payload, key) for key in payload.model_fields_set
    }
    data = DshBuilderService(db).update_draft_config(principal, app_id, changes)
    return success(data=data)


@router.get("/{app_id}/draft", summary="获取草稿配置与评审状态")
def get_draft(
    app_id: str,
    db: SyncDb,
    principal: Caller,
):
    data = DshBuilderService(db).get_draft(principal, app_id)
    return success(data=data)


@router.post("/{app_id}/review/submit", summary="提交人工审核")
def submit_review(
    app_id: str,
    payload: DshReviewActionRequest,
    db: SyncDb,
    principal: Caller,
):
    data = DshBuilderService(db).submit_review(
        principal, app_id, notes=payload.notes or ""
    )
    return success(data=data)


@router.post("/{app_id}/review/approve", summary="通过人工审核并发布")
def approve_review(
    app_id: str,
    payload: DshReviewActionRequest,
    db: SyncDb,
    principal: Caller,
):
    data = DshBuilderService(db).approve_review(
        principal, app_id, notes=payload.notes or ""
    )
    return success(data=data, msg="审核已通过，应用已发布")


@router.post("/{app_id}/review/reject", summary="驳回人工审核")
def reject_review(
    app_id: str,
    payload: DshReviewActionRequest,
    db: SyncDb,
    principal: Caller,
):
    data = DshBuilderService(db).reject_review(
        principal, app_id, notes=payload.notes or ""
    )
    return success(data=data, msg="审核已驳回")


# ==================== Builder runtime verbs (async) ====================


@router.post("/{app_id}/test-run", summary="草稿试运行（经 adapter 聚合）")
async def test_run(
    app_id: str,
    payload: DshTestRunRequest,
    db: AsyncDb,
    principal: Caller,
):
    data = await DshAgentRuntimeService(db).test_run(
        principal, app_id, message=payload.message
    )
    return success(data=data)


@router.post("/{app_id}/evaluations", summary="触发草稿评估（规则 + LLM 评分）")
async def evaluate(
    app_id: str,
    db: AsyncDb,
    principal: Caller,
):
    data = await DshAgentRuntimeService(db).evaluate(principal, app_id)
    return success(data=data)


__all__ = ["router"]
