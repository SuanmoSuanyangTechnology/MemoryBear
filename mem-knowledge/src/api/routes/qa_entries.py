"""独立问答型知识库。静态路径先于条目 ID 注册，避免导入、导出被当作 UUID。"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import tuple_

from ...application.runtime import ProcessRuntime
from ...errors import KnowledgeError
from ...models.owned import QAEntry
from ...repositories import qa
from ...services.qa import entries, imports
from ...services.qa.files import csv_block
from ..dependencies import Principal, get_runtime, manager_principal
from ..knowledge_capacity import check_workspace_capacity
from ..permission_dependencies import KNOWLEDGE_READ, qa_import_guard, require_knowledge_action
from ..schemas.common import SuccessEnvelope, success
from ..schemas.qa_entries import (
    ExpectedVersion,
    ImportMode,
    QAConfirmImport,
    QAContent,
    QAEdit,
    QAEnabled,
)

router = APIRouter(prefix="/knowledges/{kb_id}/qa-entries", tags=["qa-entries"])
User = Annotated[Principal, Depends(manager_principal)]
Runtime = Annotated[ProcessRuntime, Depends(get_runtime)]
CanImport = Annotated[Callable[[str], Awaitable[None]], Depends(qa_import_guard)]
Read = [Depends(KNOWLEDGE_READ)]
Write = [Depends(require_knowledge_action("save_config"))]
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


@router.post("", dependencies=Write)
async def add_entry(
    request: Request, kb_id: UUID, body: QAContent, principal: User, runtime: Runtime
) -> SuccessEnvelope[dict]:
    await check_workspace_capacity(request, runtime, principal)
    async with runtime.database.async_session() as db:
        return success(await entries.create(runtime, db, kb_id, principal, body))


@router.post("/import/preview")
async def preview_file(
    request: Request,
    kb_id: UUID,
    file: UploadFile,
    mode: Annotated[ImportMode, Form()],
    principal: User,
    runtime: Runtime,
    authorize: CanImport,
) -> SuccessEnvelope[dict]:
    await authorize(mode)
    await check_workspace_capacity(request, runtime, principal)
    data = await file.read(runtime.settings.max_file_size + 1)
    if len(data) > runtime.settings.max_file_size:
        raise KnowledgeError.from_code("KB_HTTP_TOO_LARGE")
    return success(
        await imports.preview(runtime, kb_id, principal, mode, file.filename or "", data)
    )


@router.post("/import", status_code=202)
async def confirm_import(
    request: Request,
    kb_id: UUID,
    body: QAConfirmImport,
    principal: User,
    runtime: Runtime,
    authorize: CanImport,
) -> SuccessEnvelope[dict]:
    await authorize(body.mode)
    await check_workspace_capacity(request, runtime, principal)
    async with runtime.database.async_session() as db:
        return success(await imports.submit(db, kb_id, principal, body))


@router.get("/import", dependencies=Read)
async def current_import(kb_id: UUID, principal: User, runtime: Runtime) -> SuccessEnvelope[dict]:
    async with runtime.database.async_session() as db:
        return success(await imports.status(db, kb_id, principal))


@router.get("/import/{task_id}", dependencies=Read)
async def import_progress(
    kb_id: UUID, task_id: UUID, principal: User, runtime: Runtime
) -> SuccessEnvelope[dict]:
    async with runtime.database.async_session() as db:
        return success(await imports.status(db, kb_id, principal, task_id))


@router.get(
    "/export",
    dependencies=[Depends(require_knowledge_action("export"))],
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


@router.patch("/{qa_id}", dependencies=Write)
async def edit_entry(
    kb_id: UUID, qa_id: UUID, body: QAEdit, principal: User, runtime: Runtime
) -> SuccessEnvelope[dict]:
    async with runtime.database.async_session() as db:
        return success(
            await entries.mutate(
                runtime,
                db,
                kb_id,
                principal,
                qa_id,
                body.expected_row_version,
                changes=body.model_dump(exclude_unset=True, exclude={"expected_row_version"}),
            )
        )


@router.patch("/{qa_id}/enabled", dependencies=Write)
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
                body.expected_row_version,
                changes={"is_enabled": body.is_enabled},
            )
        )


@router.post("/{qa_id}/index/retry", deprecated=True, dependencies=Write)
async def retry_index(
    kb_id: UUID, qa_id: UUID, body: ExpectedVersion, principal: User, runtime: Runtime
) -> SuccessEnvelope[dict]:
    async with runtime.database.async_session() as db:
        return success(
            await entries.mutate(
                runtime, db, kb_id, principal, qa_id, body.expected_row_version, retry=True
            )
        )


@router.delete("/{qa_id}", dependencies=[Depends(require_knowledge_action("delete"))])
async def delete_entry(
    kb_id: UUID,
    qa_id: UUID,
    principal: User,
    runtime: Runtime,
    expected_row_version: int = Query(..., ge=1, le=2**63 - 1),
) -> SuccessEnvelope[dict]:
    async with runtime.database.async_session() as db:
        return success(
            await entries.mutate(
                runtime, db, kb_id, principal, qa_id, expected_row_version, delete=True
            )
        )
