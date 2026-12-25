"""独立问答型知识库。静态路径先于条目 ID 注册，避免导入、导出被当作 UUID。"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import tuple_

from ...application.runtime import ProcessRuntime
from ...models.owned import QAEntry
from ...repositories import qa
from ...services.qa import entries, imports
from ...services.qa.files import csv_block
from ..dependencies import Principal, get_runtime, manager_principal
from ..import_payload import JSON_ENVELOPE_BYTES, read_import_payload
from ..knowledge_capacity import check_workspace_capacity
from ..permission_dependencies import KNOWLEDGE_READ, qa_additional_action, require_knowledge_action
from ..schemas.common import SuccessEnvelope, success
from ..schemas.qa_entries import (
    QAContent,
    QAEdit,
    QAEnabled,
    QAImportRequest,
)

router = APIRouter(prefix="/knowledges/{kb_id}/qa-entries", tags=["qa-entries"])
User = Annotated[Principal, Depends(manager_principal)]
Runtime = Annotated[ProcessRuntime, Depends(get_runtime)]
CanToggle = Annotated[Callable[[], Awaitable[None]], Depends(qa_additional_action("qa_toggle"))]
CanReplace = Annotated[Callable[[], Awaitable[None]], Depends(qa_additional_action("qa_delete"))]
Read = [Depends(KNOWLEDGE_READ)]
Edit = [Depends(require_knowledge_action("qa_update"))]
EXPORT_BATCH = 200


@router.get("", dependencies=Read)
async def list_entries(
    kb_id: UUID,
    principal: User,
    runtime: Runtime,
    keyword: str | None = None,
    is_enabled: bool | None = None,
    page: int = Query(1, ge=1),
    pagesize: int = Query(20, ge=1, le=100),
) -> SuccessEnvelope[dict]:
    async with runtime.database.async_session() as db:
        return success(
            await entries.listing(db, kb_id, principal, keyword, is_enabled, page, pagesize)
        )


@router.post("", dependencies=[Depends(require_knowledge_action("qa_create"))])
async def add_entry(
    request: Request,
    kb_id: UUID,
    body: QAContent,
    principal: User,
    runtime: Runtime,
    authorize_toggle: CanToggle,
) -> SuccessEnvelope[dict]:
    if not body.is_enabled:
        await authorize_toggle()
    await check_workspace_capacity(request, runtime, principal)
    async with runtime.database.async_session() as db:
        return success(await entries.create(runtime, db, kb_id, principal, body))


def _import_schema():
    # 请求体是流式限长读取，OpenAPI 仍从同一个 Pydantic 模型生成。
    schema = QAImportRequest.model_json_schema()
    schema["properties"]["items"]["items"] = schema.pop("$defs")["QAImportItem"]
    return schema


@router.post(
    "/import",
    status_code=202,
    dependencies=[Depends(require_knowledge_action("qa_import"))],
    summary="提交问答批量导入",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _import_schema()}},
        }
    },
)
async def submit_import(
    request: Request,
    kb_id: UUID,
    principal: User,
    runtime: Runtime,
    authorize_replace: CanReplace,
) -> SuccessEnvelope[dict]:
    body = await read_import_payload(
        request, runtime.settings.max_file_size + JSON_ENVELOPE_BYTES, QAImportRequest
    )
    if body.mode == "replace":
        await authorize_replace()
    await check_workspace_capacity(request, runtime, principal)
    return success(await imports.submit(runtime, kb_id, principal, body))


@router.get("/import", dependencies=Read, summary="查询当前问答导入或重新 Embedding 任务")
async def current_import(kb_id: UUID, principal: User, runtime: Runtime) -> SuccessEnvelope[dict]:
    async with runtime.database.async_session() as db:
        return success(await imports.status(db, kb_id, principal))


@router.get("/import/{task_id}", dependencies=Read, summary="查询问答导入或重新 Embedding 进度")
async def import_progress(
    kb_id: UUID, task_id: UUID, principal: User, runtime: Runtime
) -> SuccessEnvelope[dict]:
    async with runtime.database.async_session() as db:
        return success(await imports.status(db, kb_id, principal, task_id))


@router.get(
    "/export",
    dependencies=[Depends(require_knowledge_action("qa_export"))],
    response_class=StreamingResponse,
)
async def export_entries(
    kb_id: UUID,
    principal: User,
    runtime: Runtime,
    keyword: str | None = None,
    is_enabled: bool | None = None,
):
    async with runtime.database.async_session() as db:
        source = await qa.library(db, kb_id, principal)

    async def stream():
        cursor = None
        while True:
            async with runtime.database.async_session() as db:
                lib = await qa.library(db, kb_id, principal)
                if lib != source:
                    raise qa.conflict("导出期间库已变化，请重试")
                stmt = qa.readable_entries(lib, keyword, is_enabled)
                if cursor:
                    stmt = stmt.where(tuple_(QAEntry.updated_at, QAEntry.id) < cursor)
                rows = (await db.scalars(stmt.limit(EXPORT_BATCH))).all()
                page = [
                    dict(
                        standard_question=row.standard_question,
                        standard_answer=row.standard_answer,
                        similar_questions=row.similar_questions,
                        negative_questions=row.negative_questions,
                        is_enabled=row.is_enabled,
                        source=row.source,
                        updated_at=row.updated_at,
                    )
                    for row in rows
                ]
                header = cursor is None
                if rows:
                    cursor = rows[-1].updated_at, rows[-1].id
            yield await asyncio.to_thread(csv_block, page, header=header)
            if len(rows) < EXPORT_BATCH:
                return

    return StreamingResponse(
        stream(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''qa.csv"},
    )


@router.get("/{qa_id}", dependencies=Read)
async def get_entry(
    kb_id: UUID, qa_id: UUID, principal: User, runtime: Runtime
) -> SuccessEnvelope[dict]:
    async with runtime.database.async_session() as db:
        lib = await qa.library(db, kb_id, principal)
        return success(qa.serialize(await qa.get_entry(db, lib, qa_id), kb_id))


@router.patch("/{qa_id}", dependencies=Edit)
async def edit_entry(
    kb_id: UUID,
    qa_id: UUID,
    body: QAEdit,
    principal: User,
    runtime: Runtime,
    authorize_toggle: CanToggle,
) -> SuccessEnvelope[dict]:
    if body.is_enabled is not None:
        await authorize_toggle()
    async with runtime.database.async_session() as db:
        return success(
            await entries.mutate(
                runtime,
                db,
                kb_id,
                principal,
                qa_id,
                changes=body.model_dump(exclude_unset=True),
            )
        )


@router.patch("/{qa_id}/enabled", dependencies=[Depends(require_knowledge_action("qa_toggle"))])
async def enable_entry(
    kb_id: UUID, qa_id: UUID, body: QAEnabled, principal: User, runtime: Runtime
) -> SuccessEnvelope[dict]:
    async with runtime.database.async_session() as db:
        return success(
            await entries.mutate(
                runtime,
                db,
                kb_id,
                principal,
                qa_id,
                changes={"is_enabled": body.is_enabled},
            )
        )


@router.post("/{qa_id}/index/retry", deprecated=True, dependencies=Edit)
async def retry_index(
    kb_id: UUID, qa_id: UUID, principal: User, runtime: Runtime
) -> SuccessEnvelope[dict]:
    async with runtime.database.async_session() as db:
        return success(await entries.mutate(runtime, db, kb_id, principal, qa_id, retry=True))


@router.delete("/{qa_id}", dependencies=[Depends(require_knowledge_action("qa_delete"))])
async def delete_entry(
    kb_id: UUID,
    qa_id: UUID,
    principal: User,
    runtime: Runtime,
) -> SuccessEnvelope[dict]:
    async with runtime.database.async_session() as db:
        return success(await entries.mutate(runtime, db, kb_id, principal, qa_id, delete=True))
