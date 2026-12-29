"""分块 V1 接口。写入成功时返回 PG 当前状态及索引进度。"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from ...application.runtime import ProcessRuntime
from ...services import chunk_management as service
from ...services.chunk import get_chunk_document_snapshot
from ..dependencies import Principal, get_principal, get_runtime
from ..permission_dependencies import KNOWLEDGE_READ, require_knowledge_action
from ..schemas.chunk import (
    ChunkBatchCreate,
    ChunkCreate,
    ChunkDeleteResult,
    ChunkPage,
    ChunkUpdate,
    ChunkView,
)
from ..schemas.common import SuccessEnvelope, success

router = APIRouter(prefix="/chunks/v1", tags=["chunks-v1"])
RequestPrincipal = Annotated[Principal, Depends(get_principal)]
Runtime = Annotated[ProcessRuntime, Depends(get_runtime)]


async def _snapshot(runtime, kb_id, document_id, principal, *, writes_qa: bool = False):
    async with runtime.database.async_session() as db:
        return await get_chunk_document_snapshot(
            db, kb_id, document_id, principal, for_qa_import=writes_qa,
        )


@router.get(
    "/{kb_id}/{document_id}/chunks",
    response_model=SuccessEnvelope[ChunkPage],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def list_chunks(
    kb_id: UUID,
    document_id: UUID,
    principal: RequestPrincipal,
    runtime: Runtime,
    page: Annotated[int, Query(gt=0)] = 1,
    pagesize: Annotated[int, Query(gt=0, le=100)] = 20,
    keywords: str | None = None,
):
    snapshot = await _snapshot(runtime, kb_id, document_id, principal)
    result = await service.list_chunks(
        runtime,
        snapshot,
        page=page,
        pagesize=pagesize,
        keywords=keywords,
        versioned=True,
    )
    return success(result, msg="Query of document chunk list succeeded")


@router.get(
    "/{kb_id}/{document_id}/{doc_id}",
    response_model=SuccessEnvelope[ChunkView],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_chunk(
    kb_id: UUID,
    document_id: UUID,
    doc_id: str,
    principal: RequestPrincipal,
    runtime: Runtime,
):
    snapshot = await _snapshot(runtime, kb_id, document_id, principal)
    result = await service.get_chunk(runtime, snapshot, doc_id, versioned=True)
    return success(result, msg="Document chunk query successful")


@router.post(
    "/{kb_id}/{document_id}/chunk",
    response_model=SuccessEnvelope[ChunkView],
    dependencies=[Depends(require_knowledge_action("chunk_update"))],
)
async def create_chunk(
    kb_id: UUID,
    document_id: UUID,
    create_data: ChunkCreate,
    principal: RequestPrincipal,
    runtime: Runtime,
    request_id: UUID | None = None,
):
    snapshot = await _snapshot(
        runtime, kb_id, document_id, principal, writes_qa=create_data.is_qa,
    )
    result = await service.mutate_chunks(
        runtime, snapshot, items=[create_data], versioned=True,
        create_identity=(principal.actor_id, request_id) if request_id else None,
    )
    return success(result[0].chunk, msg="Document chunk creation successful")


@router.post(
    "/{kb_id}/{document_id}/chunk/batch",
    response_model=SuccessEnvelope[list[ChunkView]],
    dependencies=[Depends(require_knowledge_action("chunk_update"))],
)
async def create_chunks_batch(
    kb_id: UUID,
    document_id: UUID,
    batch_data: ChunkBatchCreate,
    principal: RequestPrincipal,
    runtime: Runtime,
):
    snapshot = await _snapshot(
        runtime, kb_id, document_id, principal,
        writes_qa=any(item.is_qa for item in batch_data.items),
    )
    result = await service.mutate_chunks(
        runtime,
        snapshot,
        items=batch_data.items,
        versioned=True,
        batch=True,
    )
    return success(
        [item.chunk for item in result], msg=f"Batch created {len(result)} chunks successfully"
    )


@router.put(
    "/{kb_id}/{document_id}/{doc_id}",
    response_model=SuccessEnvelope[ChunkView],
    dependencies=[Depends(require_knowledge_action("chunk_update"))],
)
async def update_chunk(
    kb_id: UUID,
    document_id: UUID,
    doc_id: str,
    update_data: ChunkUpdate,
    principal: RequestPrincipal,
    runtime: Runtime,
):
    snapshot = await _snapshot(
        runtime, kb_id, document_id, principal, writes_qa=update_data.is_qa,
    )
    result = await service.mutate_chunks(
        runtime,
        snapshot,
        chunk_id=doc_id,
        payload=update_data,
        versioned=True,
    )
    return success(result[0].chunk, msg="The document chunk has been successfully updated")


@router.delete(
    "/{kb_id}/{document_id}/{doc_id}",
    response_model=SuccessEnvelope[ChunkDeleteResult],
    dependencies=[Depends(require_knowledge_action("chunk_delete"))],
)
async def delete_chunk(
    kb_id: UUID,
    document_id: UUID,
    doc_id: str,
    principal: RequestPrincipal,
    runtime: Runtime,
):
    snapshot = await _snapshot(runtime, kb_id, document_id, principal)
    result = await service.mutate_chunks(runtime, snapshot, chunk_id=doc_id, versioned=True)
    item = result[0]
    return success(
        {"chunk_id": item.chunk_id, "index_status": item.index_status},
        msg="The document chunk has been successfully deleted",
    )
