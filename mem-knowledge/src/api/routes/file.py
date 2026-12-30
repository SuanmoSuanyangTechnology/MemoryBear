"""Internal File routes migrated from the legacy controller."""

from __future__ import annotations

import mimetypes
import uuid
from typing import Annotated, Any
from urllib.parse import quote

from error_core.codes import BizCode
from error_core.knowledge_upload import InvalidUploadFilename, validate_upload_filename
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from starlette.background import BackgroundTask

from ...application.runtime import ProcessRuntime
from ...errors import KnowledgeError
from ...infrastructure.streaming import ClosingStreamingResponse
from ...models.owned import FILE_ROLE_SOURCE, File, Knowledge
from ...repositories.file import visible_file
from ...services import file as file_service
from ...services import file_cleanup
from ...services.knowledge_file_storage import KnowledgeFileStorage
from ...services.qa_export import cleanup_export_file, iter_export_file, write_document_export
from ..dependencies import (
    Principal,
    get_optional_principal,
    get_principal,
    get_runtime,
    get_source,
    is_manager_request,
)
from ..permission_dependencies import (
    KNOWLEDGE_READ,
    require_knowledge_action,
    require_knowledge_optional_download,
)
from ..schemas.chunk import KnowledgeRetrievalSource
from ..schemas.common import SuccessEnvelope, success
from ..schemas.file import (
    BatchDownloadRequest,
    CustomTextFileCreate,
    FileUpdate,
)

router = APIRouter(prefix="/files", tags=["files"])


def _success(
    _request: Request,
    data: Any = None,
    msg: str = "OK",
) -> dict[str, Any]:
    return success(data=data, msg=msg)


async def _qa_export(
    runtime: ProcessRuntime,
    spec: file_service.QAExportSpec,
    *,
    export_available: bool = False,
) -> file_service.QAExportFile | None:
    result = await write_document_export(
        runtime,
        spec.kb_id,
        spec.document_id,
        spec.file_ext,
        export_available=export_available,
    )
    if result is None:
        return None
    path, media_type = result
    return file_service.QAExportFile(path, spec.file_name, media_type)


@router.get(
    "/{kb_id}/{parent_id}/files",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_files(
    request: Request,
    kb_id: uuid.UUID,
    parent_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    page: Annotated[int, Query(gt=0)] = 1,
    pagesize: Annotated[int, Query(gt=0, le=100)] = 20,
    orderby: Annotated[str | None, Query()] = None,
    desc: Annotated[bool, Query()] = False,
    keywords: Annotated[str | None, Query()] = None,
    file_ext: Annotated[
        str | None, Query(description="Exact value of the file_ext field, such as .pdf or folder.")
    ] = None,
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        total, items = await file_service.list_files(
            db,
            kb_id,
            parent_id,
            principal,
            page=page,
            pagesize=pagesize,
            orderby=orderby,
            desc=desc,
            keywords=keywords,
            file_ext=file_ext,
            include_has_children=file_ext == "folder" and is_manager_request(request),
        )
    return _success(
        request,
        {
            "items": items,
            "page": {
                "page": page,
                "pagesize": pagesize,
                "total": total,
                "has_next": page * pagesize < total,
            },
        },
        "Query of file list succeeded",
    )


@router.post(
    "/folder",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("create"))],
)
async def create_folder(
    request: Request,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    kb_id: uuid.UUID,
    parent_id: uuid.UUID,
    folder_name: str = "/",
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        folder = await file_service.create_folder(
            db,
            kb_id,
            parent_id,
            folder_name,
            principal,
            max_folder_depth=runtime.settings.kb_file_folder_max_depth,
        )
        data = file_service.file_to_data(folder)
    return _success(
        request,
        data,
        "Folder creation successful",
    )


@router.post(
    "/customtext",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("upload"))],
)
async def custom_text(
    request: Request,
    create_data: CustomTextFileCreate,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    kb_id: uuid.UUID,
    parent_id: uuid.UUID,
) -> SuccessEnvelope[dict[str, Any]]:
    try:
        validate_upload_filename(f"{create_data.title}.txt")
    except InvalidUploadFilename:
        raise KnowledgeError.from_code("KB_VALIDATION_ERROR", response_code=BizCode.INVALID_PARAMETER) from None
    content = create_data.content.encode("utf-8")
    if not content:
        raise KnowledgeError.from_code("KB_UPLOAD_CONTENT_EMPTY")
    if len(content) > runtime.settings.max_file_size:
        raise KnowledgeError.from_code("KB_UPLOAD_CONTENT_SIZE_LIMIT")
    storage = KnowledgeFileStorage(runtime.storage)
    async with runtime.database.async_session() as db:
        plan = await file_service.upload_content(
            db,
            storage,
            kb_id=kb_id,
            parent_id=parent_id,
            file_name=f"{create_data.title}.txt",
            file_ext=".txt",
            content=content,
            content_type="text/plain",
            principal=principal,
            inherit_parser_config=False,
        )
    outcome = await file_service.save_upload(
        runtime, storage, plan, principal, content, "text/plain"
    )
    return _success(
        request,
        outcome.document_data,
        "custom text upload successful",
    )


@router.get(
    "/{file_id}",
    dependencies=[Depends(require_knowledge_optional_download)],
)
async def get_file(
    file_id: uuid.UUID,
    principal: Annotated[Principal | None, Depends(get_optional_principal)],
    source: Annotated[KnowledgeRetrievalSource, Depends(get_source)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    original: Annotated[bool, Query()] = False,
) -> StreamingResponse:
    async with runtime.database.async_session() as db:
        if principal is None:
            if source not in {
                KnowledgeRetrievalSource.EXTERNAL_API,
                KnowledgeRetrievalSource.MANAGER_API,
            }:
                raise KnowledgeError.from_code(
                    "KB_PRINCIPAL_INVALID",
                )
            file = await file_service.get_public_file(db, file_id)
        else:
            file = await file_service.get_file(db, file_id, principal)
        if file is None:
            raise file_service._not_found()
        snapshot = (file.file_key, file.file_name, file.file_size)
        qa_spec = None if original else await file_service.get_qa_export_spec(db, file)
    if qa_spec is not None:
        export = await _qa_export(runtime, qa_spec, export_available=True)
        if export is None:
            raise file_service._not_found("KB_QA_EXPORT_EMPTY")
        return StreamingResponse(
            iter_export_file(export.path),
            media_type=export.media_type,
            headers={
                "Content-Disposition": (
                    f"attachment; filename*=UTF-8''{quote(export.filename)}"
                )
            },
            background=BackgroundTask(cleanup_export_file, export.path),
        )
    file_key, file_name, file_size = snapshot
    if not file_key:
        raise file_service._not_found("KB_FILE_STORAGE_KEY_MISSING")
    media_type = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(file_name)}"}
    # 部分媒体模型取件要求明确的原件长度，动态导出不沿用原件大小。
    if media_type.startswith(("audio/", "video/")) and file_size and file_size > 0:
        headers["Content-Length"] = str(file_size)
    return ClosingStreamingResponse(
        KnowledgeFileStorage(runtime.storage).download_stream(file_key),
        media_type=media_type,
        headers=headers,
    )


@router.post(
    "/batch-download",
    dependencies=[Depends(require_knowledge_action("download"))],
)
async def batch_download_files(
    request_body: BatchDownloadRequest,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> StreamingResponse:
    requested_ids = set(request_body.file_ids)
    async with runtime.database.async_session() as db:
        result = await db.execute(
            select(File)
            .join(Knowledge, File.kb_id == Knowledge.id)
            .where(
                File.id.in_(requested_ids),
                Knowledge.workspace_id == principal.workspace_id,
                File.file_role == FILE_ROLE_SOURCE,
                visible_file(),
            )
        )
        files = list(result.scalars().all())
        if len(files) != len(requested_ids):
            raise file_service._not_found("KB_FILE_NOT_FOUND")
        files = [file for file in files if file.file_key]
        if not files:
            raise file_service._not_found("KB_SELECTED_FILES_STORAGE_KEY_MISSING")
        specs = [await file_service.get_qa_export_spec(db, file) for file in files]
        snapshots = [file_service.stored_file_snapshot(file) for file in files]
    qa_exports = {}
    for file, spec in zip(snapshots, specs, strict=True):
        if spec and (export := await _qa_export(runtime, spec)):
            qa_exports[file.file_key] = export
    entries = file_service.build_zip_arcnames(snapshots)
    zip_name = file_service.make_zip_filename(snapshots, request_body.zip_filename)
    return ClosingStreamingResponse(
        file_service.stream_zip_files(
            entries,
            KnowledgeFileStorage(runtime.storage),
            qa_exports,
        ),
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(zip_name)}",
            "X-Total-Files": str(len(snapshots)),
        },
    )


@router.put(
    "/{file_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("save_config"))],
)
async def update_file(
    request: Request,
    file_id: uuid.UUID,
    update_data: FileUpdate,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        file = await file_service.update_file(
            db, file_id, update_data, principal,
            max_folder_depth=runtime.settings.kb_file_folder_max_depth,
        )
        data = file_service.file_to_data(file)
    return _success(
        request,
        data,
        "File information updated successfully",
    )


@router.delete(
    "/{file_id}",
    response_model=SuccessEnvelope[None],
    dependencies=[Depends(require_knowledge_action("delete"))],
)
async def delete_file(
    request: Request,
    file_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[None]:
    async with runtime.database.async_session() as db, db.begin():
        pending = await file_cleanup.request_file_deletion(db, file_id, principal.workspace_id)
    if pending:
        await file_cleanup.finish_file_deletion(
            runtime, KnowledgeFileStorage(runtime.storage), file_id
        )
    return _success(request, msg="File deleted successfully")
