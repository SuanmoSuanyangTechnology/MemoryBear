"""Internal Chunk preview and CRUD routes migrated from the legacy controller."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Annotated, Any

from elastic_transport import TransportError
from elasticsearch import ApiError
from fastapi import APIRouter, Depends, File, Query, Request, UploadFile

from ...application.runtime import ProcessRuntime
from ...errors import KnowledgeError
from ...errors.mapping import map_storage_error
from ...services import chunk as chunk_service
from ...services import chunk_storage
from ...services import file as file_service
from ...services.chunk_backfill import ensure_imported
from ...services.chunk_reader import PostgresChunkReader, PostgresChunkWriter
from ...services.knowledge_file_storage import KnowledgeFileStorage
from ...services.knowledge_retrieval import KnowledgeRetrievalService
from ...services.knowledge_retrieval_preparation import KnowledgeRetrievalPreparation
from ...services.qa_import import (
    dispatch_qa_import,
    prepare_qa_import_resources,
    validate_qa_upload,
)
from ...tasks.dispatch import TaskDispatcher
from ..dependencies import Principal, get_principal, get_runtime, get_source
from ..schemas.chunk import (
    ChunkBatchCreate,
    ChunkCreate,
    ChunkRetrieve,
    ChunkUpdate,
    HttpChunkRetrieve,
    KnowledgeRetrievalSource,
    RetrievalPolicy,
    RetrievalPolicyRequest,
    RetrieveType,
)
from ..schemas.common import SERVICE_UNAVAILABLE_RESPONSE, SuccessEnvelope, success
from ..schemas.knowledge_retrieval import prepare_retrieval_request

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chunks", tags=["chunks"])
public_retrieval_router = APIRouter(prefix="/chunks", tags=["chunks"])


def _success(
    _request: Request,
    data: Any = None,
    msg: str = "OK",
) -> dict[str, Any]:
    return success(data=data, msg=msg)


@router.get(
    "/{kb_id}/{document_id}/previewchunks",
    response_model=SuccessEnvelope[dict[str, Any]],
)
async def get_preview_chunks(
    request: Request,
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    page: Annotated[int, Query(gt=0)] = 1,
    pagesize: Annotated[int, Query(gt=0, le=100)] = 20,
    keywords: Annotated[str | None, Query()] = None,
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        snapshot = await chunk_service.get_chunk_document_snapshot(
            db,
            kb_id,
            document_id,
            principal,
            include_file=True,
        )
    try:
        binary = await KnowledgeFileStorage(runtime.storage).download(snapshot.file_key or "")
    except Exception as exc:
        raise map_storage_error(exc) from exc
    parsed = await chunk_service.preview_document(
        runtime,
        snapshot,
        binary,
    )
    chunks = chunk_service.materialize_preview_chunks(snapshot, parsed)
    if keywords:
        chunks = [chunk for chunk in chunks if keywords in chunk.page_content]
    total = len(chunks)
    offset = (page - 1) * pagesize
    return _success(
        request,
        {
            "items": chunks[offset : offset + pagesize],
            "page": {
                "page": page,
                "pagesize": pagesize,
                "total": total,
                "has_next": page * pagesize < total,
            },
        },
        (
            "Querying document chunk preview hierarchy succeeded"
            if snapshot.parent_child_mode
            else "Querying the document block preview list succeeded"
        ),
    )


@router.get(
    "/{kb_id}/{document_id}/chunks",
    response_model=SuccessEnvelope[dict[str, Any]],
)
async def get_chunks(
    request: Request,
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    page: Annotated[int, Query(gt=0)] = 1,
    pagesize: Annotated[int, Query(gt=0, le=100)] = 20,
    keywords: Annotated[str | None, Query()] = None,
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        snapshot = await chunk_service.get_chunk_document_snapshot(
            db,
            kb_id,
            document_id,
            principal,
        )
    store = await _read_store(runtime, snapshot, principal, keywords=keywords)
    result = await chunk_service.list_chunks(
        store,
        snapshot,
        page=page,
        pagesize=pagesize,
        keywords=keywords,
    )
    for chunk in result["items"]:
        chunk.metadata["score"] = None
        for child in chunk.children or []:
            child.metadata["score"] = None
    return _success(
        request,
        result,
        "Query of document chunk list succeeded",
    )


async def _read_store(
    runtime: ProcessRuntime,
    snapshot: chunk_service.ChunkDocumentSnapshot,
    principal: Principal,
    *,
    keywords: str | None = None,
):
    postgres = chunk_storage.reads_postgres(runtime)
    if postgres:
        await asyncio.to_thread(
            ensure_imported, runtime, snapshot.knowledge_id, snapshot.document_id,
        )
        if not keywords:
            return PostgresChunkReader(runtime, snapshot.knowledge_id, snapshot.document_id)
    async with runtime.database.async_session() as db:
        embedding_config = await chunk_service.resolve_embedding_config(db, snapshot, principal)
    search = chunk_service.build_chunk_store(
        runtime, await runtime.elasticsearch.client(), snapshot, embedding_config,
        tenant_id=principal.tenant_id, for_mutation=False,
    )
    if postgres:
        return PostgresChunkReader(
            runtime, snapshot.knowledge_id, snapshot.document_id, search=search,
        )
    return search


async def _mutation_store(
    runtime: ProcessRuntime,
    snapshot: chunk_service.ChunkDocumentSnapshot,
    principal: Principal,
    *,
    batch: bool = False,
    versioned_api: bool = False,
    deleting: bool = False,
):
    if chunk_storage.writes_enabled(runtime):
        await asyncio.to_thread(
            ensure_imported, runtime, snapshot.knowledge_id, snapshot.document_id,
        )
        return PostgresChunkWriter(
            runtime, snapshot.knowledge_id, snapshot.document_id, batch=batch,
            versioned_api=versioned_api,
        )
    embedding_config = None
    if not deleting:
        async with runtime.database.async_session() as db:
            embedding_config = await chunk_service.resolve_embedding_config(db, snapshot, principal)
    return chunk_service.build_chunk_store(
        runtime, await runtime.elasticsearch.client(), snapshot, embedding_config,
        tenant_id=principal.tenant_id,
    )


async def _count_legacy_chunks(runtime, snapshot, delta: int) -> None:
    if not chunk_storage.writes_enabled(runtime):
        async with runtime.database.async_session() as db:
            await chunk_service.update_document_chunk_count(db, snapshot, delta)


async def _apply_chunk_update(store, chunk, update_data) -> None:
    chunk.page_content = update_data.chunk_content
    patch = update_data.qa_metadata if update_data.is_qa else {}
    chunk.metadata.update(patch)
    if isinstance(store, PostgresChunkWriter):
        await store.update_chunk(chunk, meta_patch=patch)
    else:
        await store.update_chunk(chunk)


@router.post(
    "/{kb_id}/{document_id}/chunk",
    response_model=SuccessEnvelope[dict[str, Any]],
)
async def create_chunk(
    request: Request,
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    create_data: ChunkCreate,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        snapshot = await chunk_service.get_chunk_document_snapshot(
            db,
            kb_id,
            document_id,
            principal,
        )
    chunk_service.validate_chunk_create(snapshot.parent_child_mode, create_data)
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
    await store.add_chunks([chunk])
    await _count_legacy_chunks(runtime, snapshot, 1)
    await chunk_service.dispatch_graph_best_effort(snapshot)
    return _success(
        request,
        chunk.model_dump(mode="json"),
        "Document chunk creation successful",
    )


@router.post(
    "/{kb_id}/{document_id}/chunk/batch",
    response_model=SuccessEnvelope[list[dict[str, Any]]],
)
async def create_chunks_batch(
    request: Request,
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    batch_data: ChunkBatchCreate,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[list[dict[str, Any]]]:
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
    for item in batch_data.items:
        chunk_service.validate_chunk_create(snapshot.parent_child_mode, item)
    store = await _mutation_store(runtime, snapshot, principal, batch=True)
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
    await store.add_chunks(chunks)
    await _count_legacy_chunks(runtime, snapshot, len(chunks))
    await chunk_service.dispatch_graph_best_effort(snapshot)
    return _success(
        request,
        [chunk.model_dump(mode="json") for chunk in chunks],
        f"Batch created {len(chunks)} chunks successfully",
    )


@router.get(
    "/{kb_id}/{document_id}/{doc_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
)
async def get_chunk(
    request: Request,
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    doc_id: str,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        snapshot = await chunk_service.get_chunk_document_snapshot(
            db,
            kb_id,
            document_id,
            principal,
        )
    store = await _read_store(runtime, snapshot, principal)
    chunk = await chunk_service.require_owned_chunk(store, snapshot, doc_id)
    if isinstance(store, PostgresChunkReader):
        # 兼容详情原有的 ES 按 ID 查询分数。正文与权限仍以 PG 为准。
        try:
            async with asyncio.timeout(0.75):
                async with runtime.database.async_session() as db:
                    embedding_config = await chunk_service.resolve_embedding_config(
                        db, snapshot, principal,
                    )
                search = chunk_service.build_chunk_store(
                    runtime, await runtime.elasticsearch.client(), snapshot, embedding_config,
                    tenant_id=principal.tenant_id, for_mutation=False,
                )
                chunk.metadata["score"] = await search.get_segment_score(doc_id)
        except (ApiError, TransportError, KnowledgeError, RuntimeError, TimeoutError):
            logger.debug("分块详情评分暂不可用 document_id=%s chunk_id=%s", document_id, doc_id,
                         exc_info=True)
    return _success(
        request,
        chunk.model_dump(mode="json"),
        "Document chunk query successful",
    )


@router.put(
    "/{kb_id}/{document_id}/{doc_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
)
async def update_chunk(
    request: Request,
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    doc_id: str,
    update_data: ChunkUpdate,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        snapshot = await chunk_service.get_chunk_document_snapshot(
            db,
            kb_id,
            document_id,
            principal,
        )
    store = await _mutation_store(runtime, snapshot, principal)
    chunk = await chunk_service.require_owned_chunk(store, snapshot, doc_id)
    await _apply_chunk_update(store, chunk, update_data)
    await chunk_service.dispatch_graph_best_effort(snapshot)
    return _success(
        request,
        chunk.model_dump(mode="json"),
        "The document chunk has been successfully updated",
    )


@router.delete("/{kb_id}/{document_id}/{doc_id}", response_model=SuccessEnvelope[None])
async def delete_chunk(
    request: Request,
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    doc_id: str,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    force_refresh: Annotated[bool, Query()] = False,
) -> SuccessEnvelope[None]:
    async with runtime.database.async_session() as db:
        snapshot = await chunk_service.get_chunk_document_snapshot(
            db,
            kb_id,
            document_id,
            principal,
        )
    store = await _mutation_store(runtime, snapshot, principal, deleting=True)
    await chunk_service.require_owned_chunk(store, snapshot, doc_id)
    await store.delete_by_ids([doc_id], refresh=force_refresh)
    await _count_legacy_chunks(runtime, snapshot, -1)
    await chunk_service.dispatch_graph_best_effort(snapshot)
    return _success(
        request,
        msg="The document chunk has been successfully deleted",
    )


@router.get("/retrieve_type", response_model=SuccessEnvelope[list[str]])
async def get_retrieve_types(
    request: Request,
    source: Annotated[KnowledgeRetrievalSource, Depends(get_source)],
) -> SuccessEnvelope[list[str]]:
    return _success(
        request,
        [
            kind.value if source is KnowledgeRetrievalSource.EXTERNAL_API else kind.public_value
            for kind in RetrieveType
            if kind != RetrieveType.WIKI_FAQ
            or source in {
                KnowledgeRetrievalSource.MANAGER_API,
                KnowledgeRetrievalSource.EXTERNAL_API,
            }
        ],
        "Successfully obtained the retrieval type",
    )


@router.post(
    "/retrieval-policy",
    response_model=SuccessEnvelope[RetrievalPolicy],
)
async def get_retrieval_policy(
    request: Request,
    policy_request: RetrievalPolicyRequest,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[RetrievalPolicy]:
    async with runtime.database.async_session() as db:
        policy = await KnowledgeRetrievalPreparation.prepare_policy_with_db(
            db,
            policy_request,
            principal,
        )
    return _success(
        request,
        policy.model_dump(mode="json", by_alias=True),
        "retrieval policy resolved",
    )


@router.post(
    "/retrieval",
    response_model=SuccessEnvelope[Any],
    responses=SERVICE_UNAVAILABLE_RESPONSE,
)
async def retrieve_chunks(
    request: Request,
    retrieve_data: ChunkRetrieve,
    principal: Annotated[Principal, Depends(get_principal)],
    source: Annotated[KnowledgeRetrievalSource, Depends(get_source)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[Any]:
    retrieval_request = prepare_retrieval_request(retrieve_data, source)
    if retrieve_data.metadata_filters_resolved:
        retrieval_request.mark_metadata_filters_resolved()
    result = await KnowledgeRetrievalService.retrieve_async(
        runtime,
        retrieval_request,
        principal,
    )
    data = result.model_dump(mode="json") if result.has_graph_data() else result.chunks
    return _success(request, data, "retrieval successful")


@public_retrieval_router.post(
    "/retrieval",
    response_model=SuccessEnvelope[Any],
    responses=SERVICE_UNAVAILABLE_RESPONSE,
)
async def retrieve_public_chunks(
    request: Request,
    retrieve_data: HttpChunkRetrieve,
    principal: Annotated[Principal, Depends(get_principal)],
    source: Annotated[KnowledgeRetrievalSource, Depends(get_source)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[Any]:
    # 保留省略值与显式 null 的差异，只把公开模型已验证的字段交给内部检索。
    payload = ChunkRetrieve.model_validate(retrieve_data.model_dump(exclude_unset=True))
    return await retrieve_chunks(request, payload, principal, source, runtime)


@router.post("/{kb_id}/import_qa", response_model=SuccessEnvelope[dict[str, str]])
async def import_qa_new_doc(
    request: Request,
    kb_id: uuid.UUID,
    file: Annotated[UploadFile, File(description="CSV or Excel QA file")],
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    parent_id: Annotated[uuid.UUID | None, Query()] = None,
) -> SuccessEnvelope[dict[str, str]]:
    filename = file.filename or ""
    content = await file.read()
    validate_qa_upload(filename, content)
    storage = KnowledgeFileStorage(runtime.storage)
    async with runtime.database.async_session() as db:
        plan = await prepare_qa_import_resources(
            db,
            storage,
            kb_id=kb_id,
            parent_id=parent_id,
            filename=filename,
            content=content,
            content_type=file.content_type,
            principal=principal,
        )
    resources = await file_service.save_upload(
        runtime, storage, plan, principal, content, file.content_type
    )
    task_id = await dispatch_qa_import(
        runtime,
        TaskDispatcher(runtime=runtime),
        kb_id,
        resources.document_id,
        filename,
        file_key=plan.file_key,
    )
    return _success(
        request,
        {
            "task_id": task_id,
            "document_id": str(resources.document_id),
            "file_id": str(resources.file_id),
        },
        "QA 导入任务已提交，后台处理中",
    )


@router.post(
    "/{kb_id}/{document_id}/import_qa",
    response_model=SuccessEnvelope[dict[str, str]],
)
async def import_qa_chunks(
    request: Request,
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    file: Annotated[UploadFile, File(description="CSV or Excel QA file")],
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, str]]:
    filename = file.filename or ""
    content = await file.read()
    validate_qa_upload(filename, content, require_non_empty=False)
    async with runtime.database.async_session() as db:
        snapshot = await chunk_service.get_chunk_document_snapshot(
            db,
            kb_id,
            document_id,
            principal,
        )
    task_id = await dispatch_qa_import(
        runtime,
        TaskDispatcher(runtime=runtime),
        snapshot.knowledge_id,
        snapshot.document_id,
        filename,
        content,
    )
    return _success(
        request,
        {"task_id": task_id},
        "QA 导入任务已提交，后台处理中",
    )


__all__ = ["router"]
