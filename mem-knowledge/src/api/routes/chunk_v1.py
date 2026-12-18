"""Versioned chunk mutations with document and embedding token limits."""

import asyncio
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends

from ...application.runtime import ProcessRuntime
from ...errors import KnowledgeError
from ...errors.mapping import handle_chunk_embedding_length
from ...services import chunk as chunk_service
from ..dependencies import Principal, get_principal, get_runtime
from ..permission_dependencies import require_knowledge_action
from ..schemas.chunk import ChunkBatchCreate, ChunkCreate, ChunkUpdate
from ..schemas.common import SuccessEnvelope, success
from .chunk import _mutation_store

router = APIRouter(prefix="/chunks/v1", tags=["chunks-v1"])


@router.post(
    "/{kb_id}/{document_id}/chunk",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("chunk_update"))],
)
async def create_chunk(
    kb_id: UUID,
    document_id: UUID,
    create_data: ChunkCreate,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    """Create a chunk within the document's configured token limit."""
    async with runtime.database.async_session() as db:
        snapshot = await chunk_service.get_chunk_document_snapshot(
            db,
            kb_id,
            document_id,
            principal,
        )
    await asyncio.to_thread(
        chunk_service.validate_new_chunks, snapshot.configuration, [create_data],
    )
    store = await _mutation_store(runtime, snapshot, principal)
    _, latest = await store.search_by_segment(
        document_id=str(document_id),
        pagesize=1,
        page=1,
        asc=False,
    )
    current_sort_id = int(latest[0].metadata.get("sort_id", 0)) if latest else 0
    chunk = chunk_service.build_new_chunks(
        snapshot,
        [create_data],
        current_sort_id=current_sort_id,
    )[0]
    with handle_chunk_embedding_length():
        await store.add_chunks([chunk])
    async with runtime.database.async_session() as db:
        await chunk_service.update_document_chunk_count(db, snapshot, 1)
    await chunk_service.dispatch_graph_best_effort(snapshot)
    return success(
        chunk.model_dump(mode="json"),
        msg="Document chunk creation successful",
    )


@router.post(
    "/{kb_id}/{document_id}/chunk/batch",
    response_model=SuccessEnvelope[list[dict[str, Any]]],
    dependencies=[Depends(require_knowledge_action("chunk_update"))],
)
async def create_chunks_batch(
    kb_id: UUID,
    document_id: UUID,
    batch_data: ChunkBatchCreate,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    """Validate every chunk's token limit before writing the batch."""
    if len(batch_data.items) > runtime.settings.max_chunk_batch_size:
        raise KnowledgeError.from_code(
            "KB_CHUNK_BATCH_LIMIT",
            params={"max_count": runtime.settings.max_chunk_batch_size},
        )
    async with runtime.database.async_session() as db:
        snapshot = await chunk_service.get_chunk_document_snapshot(
            db,
            kb_id,
            document_id,
            principal,
        )
    await asyncio.to_thread(
        chunk_service.validate_new_chunks, snapshot.configuration, batch_data.items, batch=True,
    )
    store = await _mutation_store(runtime, snapshot, principal)
    _, latest = await store.search_by_segment(
        document_id=str(document_id),
        pagesize=1,
        page=1,
        asc=False,
    )
    current_sort_id = int(latest[0].metadata.get("sort_id", 0)) if latest else 0
    chunks = chunk_service.build_new_chunks(
        snapshot,
        batch_data.items,
        current_sort_id=current_sort_id,
    )
    with handle_chunk_embedding_length():
        await store.add_chunks(chunks)
    async with runtime.database.async_session() as db:
        await chunk_service.update_document_chunk_count(db, snapshot, len(chunks))
    await chunk_service.dispatch_graph_best_effort(snapshot)
    return success(
        [chunk.model_dump(mode="json") for chunk in chunks],
        msg=f"Batch created {len(chunks)} chunks successfully",
    )


@router.put(
    "/{kb_id}/{document_id}/{doc_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("chunk_update"))],
)
async def update_chunk(
    kb_id: UUID,
    document_id: UUID,
    doc_id: str,
    update_data: ChunkUpdate,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    """Limit edits to the larger of the configured and existing token counts."""
    async with runtime.database.async_session() as db:
        snapshot = await chunk_service.get_chunk_document_snapshot(
            db,
            kb_id,
            document_id,
            principal,
        )
    store = await _mutation_store(runtime, snapshot, principal)
    chunk = await chunk_service.require_owned_chunk(store, snapshot, doc_id)
    await asyncio.to_thread(
        chunk_service.validate_chunk_length, snapshot.configuration, update_data.chunk_content,
        update_data.qa_metadata or chunk.metadata, current=chunk,
    )
    chunk.page_content = update_data.chunk_content
    if update_data.is_qa:
        chunk.metadata.update(update_data.qa_metadata)
    with handle_chunk_embedding_length():
        await store.update_chunk(chunk)
    await chunk_service.dispatch_graph_best_effort(snapshot)
    return success(
        chunk.model_dump(mode="json"),
        msg="The document chunk has been successfully updated",
    )
