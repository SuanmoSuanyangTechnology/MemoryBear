"""Internal Knowledge routes migrated from the legacy controller."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Mapping
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import WrapValidator
from sqlalchemy import select
from starlette.background import BackgroundTask

from ...application.runtime import ProcessRuntime
from ...errors import KnowledgeError
from ...errors.mapping import map_connector_check_error, map_model_error
from ...errors.model_errors import ModelRole
from ...models.owned import FILE_ROLE_SOURCE, File, KnowledgeType, ParserType, PermissionType
from ...parser_configuration.api import require_sync_source
from ...rag.integrations.feishu import FeishuAPIClient
from ...rag.integrations.yuque import YuqueAPIClient
from ...rag.knowledge_graph.config import (
    GraphPipeline,
    resolve_graph_pipeline,
)
from ...rag.knowledge_graph.elasticsearch_store import GraphElasticsearchStore
from ...rag.retrieval.async_elasticsearch import collection_name_for_knowledge
from ...repositories.chunk_reads import deleting_sources
from ...repositories.file import visible_file
from ...repositories.model_registry import AsyncSQLModelRegistry
from ...repositories.parser_configuration import AsyncParserConfigurationRepository
from ...services import file as file_service
from ...services import graph as graph_service
from ...services import knowledge as knowledge_service
from ...services import knowledge_copy as knowledge_copy_service
from ...services.document_upload_policy import DOCUMENT_UPLOAD_EXTENSIONS
from ...services.knowledge_commands import (
    dispatch_graph_transition,
    dispatch_reparse_snapshots,
    dispatch_sync,
    load_reparse_snapshots,
)
from ...services.knowledge_file_storage import KnowledgeFileStorage
from ...services.knowledge_model_validation import validate_requested_knowledge_model_availability
from ...services.qa_export import (
    cleanup_export_file,
    iter_export_file,
    make_qa_export_filename,
    write_document_export,
    write_knowledge_csv,
)
from ...tasks.dispatch import TaskDispatcher
from ...tasks.state import (
    claim_or_get_rebuild_job_async,
    release_rebuild_job_async,
)
from ..dependencies import (
    Principal,
    get_principal,
    get_runtime,
    get_source,
    require_knowledge_copy_principal,
)
from ..error_handlers import render_error
from ..knowledge_capacity import check_workspace_capacity
from ..permission_dependencies import (
    KNOWLEDGE_READ,
    exempt,
    knowledge_update_guard,
    require_knowledge_action,
)
from ..query_validation import localized_query_validation
from ..schemas.chunk import KnowledgeRetrievalSource
from ..schemas.common import SERVICE_UNAVAILABLE_RESPONSE, SuccessEnvelope, success
from ..schemas.file import KBBatchDownloadRequest
from ..schemas.knowledge import (
    KnowledgeChunkPolicy,
    KnowledgeCreate,
    KnowledgeUpdate,
    project_public_knowledge_data,
)

router = APIRouter(prefix="/knowledges", tags=["knowledges"])

logger = logging.getLogger(__name__)

def _provider_status_code(exc: BaseException) -> int | None:
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        response = getattr(current, "response", None)
        status = getattr(current, "status_code", None)
        if status is None:
            status = getattr(response, "status_code", None)
        if status is None and isinstance(response, Mapping):
            status = response.get("status_code")
        try:
            if status is not None:
                return int(status)
        except (TypeError, ValueError):
            pass
        for wrapped in (current.__cause__, current.__context__):
            if isinstance(wrapped, BaseException):
                pending.append(wrapped)
    return None


def _success(
    _request: Request,
    data: Any = None,
    msg: str = "OK",
) -> dict[str, Any]:
    return success(data=data, msg=msg)


@router.get("/knowledgetype", response_model=SuccessEnvelope[list[str]])
@exempt("知识库类型枚举：公开字典接口")
async def get_knowledge_types(request: Request) -> SuccessEnvelope[list[str]]:
    return _success(
        request,
        list(KnowledgeType),
        "Successfully obtained the knowledge type",
    )


@router.get("/permissiontype", response_model=SuccessEnvelope[list[str]])
@exempt("知识库权限类型枚举：公开字典接口")
async def get_permission_types(request: Request) -> SuccessEnvelope[list[str]]:
    return _success(
        request,
        list(PermissionType),
        "Successfully obtained the knowledge permission type",
    )


@router.get("/parsertype", response_model=SuccessEnvelope[list[str]])
@exempt("解析器类型枚举：公开字典接口")
async def get_parser_types(request: Request) -> SuccessEnvelope[list[str]]:
    return _success(
        request,
        list(ParserType),
        "Successfully obtained the knowledge parser type",
    )


@router.get(
    "/knowledge_graph_entity_types",
    response_model=SuccessEnvelope[str],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_knowledge_graph_entity_types(
    request: Request,
    llm_id: uuid.UUID,
    scenario: str,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[str]:
    async with runtime.database.async_session() as db:
        config = await AsyncSQLModelRegistry(db).get_model_config(
            llm_id,
            principal.tenant_id,
        )
    if config is None:
        raise KnowledgeError.from_code("KB_GRAPH_ENTITY_MODEL_CONFIG_INVALID")
    try:
        result = await graph_service.graph_entity_types(
            runtime,
            config,
            principal.tenant_id,
            scenario,
        )
    except KnowledgeError:
        raise
    except Exception as exc:
        logger.warning(
            "Graph entity type model unavailable llm_id=%s error_type=%s "
            "provider_status=%s",
            llm_id,
            type(exc).__name__,
            _provider_status_code(exc),
        )
        raise map_model_error(exc, model_role=ModelRole.GRAPH_ENTITY) from exc
    return _success(
        request,
        result,
        "Successfully obtained knowledge graph entity types",
    )


@router.get(
    "/check/yuque/auth",
    response_model=SuccessEnvelope[None],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def check_yuque_auth(
    request: Request,
    yuque_user_id: str,
    yuque_token: str,
    _principal: Annotated[Principal, Depends(get_principal)],
) -> SuccessEnvelope[None]:
    try:
        async with YuqueAPIClient(yuque_user_id, yuque_token) as client:
            repositories = await client.get_user_repos()
    except Exception as exc:
        raise map_connector_check_error(exc) from exc
    if not repositories:
        return render_error(request, KnowledgeError.from_code("KB_YUQUE_AUTH_INVALID"))
    return _success(request, msg="Successfully auth yuque info")


@router.get(
    "/check/feishu/auth",
    response_model=SuccessEnvelope[None],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def check_feishu_auth(
    request: Request,
    feishu_app_id: str,
    feishu_app_secret: str,
    feishu_folder_token: str,
    _principal: Annotated[Principal, Depends(get_principal)],
) -> SuccessEnvelope[None]:
    try:
        async with FeishuAPIClient(feishu_app_id, feishu_app_secret) as client:
            files = await client.list_all_folder_files(
                feishu_folder_token, recursive=True, validate_root_folder=True
            )
    except Exception as exc:
        raise map_connector_check_error(exc) from exc
    if not files:
        return render_error(request, KnowledgeError.from_code("KB_FEISHU_AUTH_INVALID"))
    return _success(request, msg="Successfully auth feishu info")


@router.get(
    "/knowledges",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_knowledges(
    request: Request,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    source: Annotated[KnowledgeRetrievalSource, Depends(get_source)],
    parent_id: Annotated[uuid.UUID | None, Query(description="parent folder id")] = None,
    page: Annotated[int, Query(gt=0)] = 1,
    pagesize: Annotated[int, Query(gt=0, le=100)] = 20,
    orderby: Annotated[str | None, Query()] = None,
    desc: Annotated[bool, Query()] = False,
    keywords: Annotated[str | None, Query()] = None,
    kb_ids: Annotated[str | None, Query()] = None,
    status: Annotated[
        int | None,
        Query(ge=0, le=1, description="0: disabled, 1: enabled"),
        WrapValidator(localized_query_validation),
    ] = None,
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        total, items = await knowledge_service.list_knowledges(
            db,
            principal,
            parent_id=parent_id,
            page=page,
            pagesize=pagesize,
            orderby=orderby,
            desc=desc,
            keywords=keywords,
            kb_ids=kb_ids,
            status=status,
        )
    if source is KnowledgeRetrievalSource.EXTERNAL_API:
        items = [project_public_knowledge_data(item) for item in items]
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
        "Query of knowledge base list successful",
    )


@router.post(
    "/knowledge",
    response_model=SuccessEnvelope[dict[str, Any]],
    responses=SERVICE_UNAVAILABLE_RESPONSE,
    dependencies=[Depends(require_knowledge_action("create"))],
)
async def create_knowledge(
    request: Request,
    create_data: KnowledgeCreate,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    source: Annotated[KnowledgeRetrievalSource, Depends(get_source)],
) -> SuccessEnvelope[dict[str, Any]]:
    await check_workspace_capacity(request, runtime, principal)
    await validate_requested_knowledge_model_availability(
        create_data.model_dump(exclude_unset=True), principal, runtime.model_runtime
    )
    async with runtime.database.async_session() as db:
        knowledge = await knowledge_service.create_knowledge(
            db,
            create_data,
            principal,
            max_folder_depth=runtime.settings.kb_knowledge_folder_max_depth,
        )
        data = await knowledge_service.knowledge_to_data(db, knowledge)
    if source is KnowledgeRetrievalSource.EXTERNAL_API:
        data = project_public_knowledge_data(data)
    return _success(
        request,
        data,
        "The knowledge base has been successfully created",
    )


@router.post(
    "/{knowledge_id}/copy",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("copy"))],
)
async def copy_knowledge(
    request: Request,
    knowledge_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require_knowledge_copy_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    name: Annotated[
        str | None, Body(embed=True, description="Optional copied knowledge name")
    ] = None,
) -> SuccessEnvelope[dict[str, Any]]:
    await check_workspace_capacity(request, runtime, principal)
    async with runtime.database.async_session() as db:
        data = await knowledge_copy_service.copy_knowledge_configuration(
            db,
            knowledge_id,
            principal,
            name=name,
        )
    return _success(
        request,
        data,
        "The knowledge base configuration has been successfully copied",
    )


@router.get(
    "/{knowledge_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_knowledge(
    request: Request,
    knowledge_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    source: Annotated[KnowledgeRetrievalSource, Depends(get_source)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        knowledge = await knowledge_service.get_knowledge(db, knowledge_id, principal)
        if knowledge is None:
            raise knowledge_service._not_found()
        data = await knowledge_service.build_knowledge_detail_data(db, knowledge)
    if source is KnowledgeRetrievalSource.EXTERNAL_API:
        data = project_public_knowledge_data(data)
    return _success(
        request,
        data,
        "Successfully obtained knowledge base information",
    )


@router.get(
    "/{knowledge_id}/chunk-policy",
    response_model=SuccessEnvelope[KnowledgeChunkPolicy],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_knowledge_chunk_policy(
    request: Request,
    knowledge_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    async with runtime.database.async_session() as db:
        knowledge = await knowledge_service.get_knowledge(db, knowledge_id, principal)
        if knowledge is None:
            raise knowledge_service._not_found()
        config = await AsyncParserConfigurationRepository(db).get_effective_knowledge(knowledge_id)
        if config is None:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_PARSER_CONFIG_INVALID")
        parent_child_mode = (
            None if config.chunk_method is None else config.chunk_method == "parent_child"
        )
        allowed_extensions = [] if knowledge.is_folder else list(DOCUMENT_UPLOAD_EXTENSIONS)
    return _success(
        request,
        KnowledgeChunkPolicy(
            parent_child_mode=parent_child_mode,
            max_file_size=runtime.settings.max_file_size,
            allowed_extensions=allowed_extensions,
        ),
        "Successfully obtained knowledge base chunk policy",
    )


@router.put(
    "/{knowledge_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
    responses=SERVICE_UNAVAILABLE_RESPONSE,
)
async def update_knowledge(
    request: Request,
    knowledge_id: uuid.UUID,
    update_data: KnowledgeUpdate,
    authorize_update: Annotated[Any, Depends(knowledge_update_guard(allow_share=True))],
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    source: Annotated[KnowledgeRetrievalSource, Depends(get_source)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        plan = await knowledge_service.prepare_knowledge_update(
            db,
            knowledge_id,
            update_data,
            principal,
            max_folder_depth=runtime.settings.kb_knowledge_folder_max_depth,
        )
        await authorize_update(plan)
        await validate_requested_knowledge_model_availability(
            update_data.model_dump(exclude_unset=True), principal, runtime.model_runtime
        )
        if plan.delete_vector_index and plan.write_input_error is None:
            await (await runtime.elasticsearch.client()).indices.delete(
                index=collection_name_for_knowledge(knowledge_id),
                ignore_unavailable=True,
            )
        outcome = await knowledge_service.apply_knowledge_update(
            db,
            plan,
            principal,
            wiki_backfill_batch_size=runtime.settings.kb_wiki_backfill_batch_size,
            max_folder_depth=runtime.settings.kb_knowledge_folder_max_depth,
        )
    message = await dispatch_knowledge_update(request, runtime, outcome)
    response_data = outcome.response_data
    if source is KnowledgeRetrievalSource.EXTERNAL_API and response_data is not None:
        response_data = project_public_knowledge_data(response_data)
    return _success(request, response_data, message)


async def dispatch_knowledge_update(
    request: Request,
    runtime: ProcessRuntime,
    outcome: knowledge_service.KnowledgeMutationOutcome,
) -> str:
    """Both management versions use the same saved-update dispatch behavior."""
    knowledge_id = outcome.knowledge_id
    if outcome.invalidate_workspace_id is not None:
        await knowledge_service.invalidate_storage_type_cache(
            runtime.redis,
            outcome.invalidate_workspace_id,
        )
    dispatcher = TaskDispatcher(runtime=runtime)
    graph_dispatch_failed = False
    reparse_dispatch_failed = False
    if outcome.wiki_backfill_required:
        from ...rag.wiki.config import (
            BACKFILL_REGISTERED_HEADER,
            BACKFILL_TASK,
            WIKI_QUEUE,
        )
        from ...rag.wiki.diagnostics import diagnostic_json, exception_details
        from ...services.wiki.backfill import confirm_batch_trigger, record_backfill_publish_failure
        from ...services.wiki.runtime import transaction

        batch_sent = False
        try:
            if runtime.settings.wiki_batch_enabled(knowledge_id):
                from ...services.wiki.wakeup import wake_batch

                batch_sent = await asyncio.to_thread(
                    wake_batch, runtime, knowledge_id, outcome.wiki_backfill_task_id
                )
            else:
                await dispatcher.send(BACKFILL_TASK, kwargs={
                    "kb_id": str(knowledge_id), "upper_at_ms": outcome.wiki_backfill_upper_at_ms,
                }, queue=WIKI_QUEUE, task_id=outcome.wiki_backfill_task_id,
                    headers={BACKFILL_REGISTERED_HEADER: True})
        except Exception as exc:
            logger.error(
                "Wiki 配置与待处理状态已保存，但补录派发失败 "
                "knowledge_id=%s admission_id=%s stage=backfill_publish 失败详情=%s",
                knowledge_id, outcome.wiki_backfill_task_id,
                diagnostic_json(exception_details(exc)),
            )
            try:
                await asyncio.to_thread(
                    transaction, runtime, record_backfill_publish_failure,
                    knowledge_id, outcome.wiki_backfill_task_id,
                    runtime.settings.kb_wiki_backfill_batch_size,
                )
            except Exception as state_exc:
                logger.error(
                    "Wiki 补录派发失败状态保存失败 "
                    "knowledge_id=%s admission_id=%s stage=backfill_failure_state 失败详情=%s",
                    knowledge_id, outcome.wiki_backfill_task_id,
                    diagnostic_json(exception_details(state_exc)),
                )
            raise KnowledgeError.from_code("KB_WIKI_BACKFILL_DISPATCH_FAILED") from exc
        if batch_sent:
            await asyncio.to_thread(
                transaction, runtime, confirm_batch_trigger,
                knowledge_id, outcome.wiki_backfill_task_id,
            )
    if outcome.graph_enabled_before is not None:
        try:
            await dispatch_graph_transition(
                dispatcher,
                knowledge_id,
                outcome.graph_enabled_before,
                outcome.parser_config,
            )
        except Exception:
            graph_dispatch_failed = True
            logger.exception(
                "Failed to dispatch graph transition knowledge_id=%s",
                knowledge_id,
            )
    if outcome.reparse_required:
        try:
            async with runtime.database.async_session() as db:
                snapshots, skipped = await load_reparse_snapshots(db, knowledge_id)
            await dispatch_reparse_snapshots(
                await runtime.redis.client(),
                dispatcher,
                snapshots,
                skipped=skipped,
            )
        except Exception:
            reparse_dispatch_failed = True
            logger.exception(
                "Failed to dispatch reparse tasks knowledge_id=%s",
                knowledge_id,
            )
    message = "The knowledge base information has been successfully updated"
    if graph_dispatch_failed or reparse_dispatch_failed:
        from ..error_handlers import request_locale

        notices = {
            (True, False): (
                "配置已保存，图谱任务派发未完成，请查看文档处理状态。",
                "The configuration was saved, but graph task dispatch was not completed. "
                "Check document processing status.",
            ),
            (False, True): (
                "配置已保存，文档重解析任务派发未完成，请查看文档处理状态。",
                "The configuration was saved, but document reprocessing task dispatch was not "
                "completed. Check document processing status.",
            ),
            (True, True): (
                "配置已保存，图谱和文档重解析任务派发未完成，请查看文档处理状态。",
                "The configuration was saved, but graph and document reprocessing task dispatch "
                "was not completed. Check document processing status.",
            ),
        }
        message = notices[(graph_dispatch_failed, reparse_dispatch_failed)][
            1 if request_locale(request) == "en" else 0
        ]
    return message


@router.delete(
    "/{knowledge_id}",
    response_model=SuccessEnvelope[None],
    dependencies=[Depends(require_knowledge_action("delete"))],
)
async def delete_knowledge(
    request: Request,
    knowledge_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[None]:
    async with runtime.database.async_session() as db:
        outcome = await knowledge_service.soft_delete_knowledge(
            db,
            knowledge_id,
            principal,
        )
    if outcome.invalidate_workspace_id is not None:
        await knowledge_service.invalidate_storage_type_cache(
            runtime.redis,
            outcome.invalidate_workspace_id,
        )
    return _success(
        request,
        msg="The knowledge base has been successfully deleted",
    )


@router.get(
    "/{knowledge_id}/knowledge_graph",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_knowledge_graph(
    request: Request,
    knowledge_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        knowledge = await knowledge_service.get_knowledge(db, knowledge_id, principal)
        if knowledge is None:
            raise knowledge_service._not_found()
        snapshot = knowledge_service.knowledge_snapshot(knowledge)
    try:
        pipeline = resolve_graph_pipeline(snapshot.parser_config)
        store = (
            GraphElasticsearchStore(
                await runtime.elasticsearch.client(),
                excluded_documents=await deleting_sources(runtime, [knowledge_id]),
            )
            if pipeline is GraphPipeline.EVIDENCE
            else None
        )
        data = await graph_service.get_graph(snapshot, store)
    except ValueError as exc:
        raise KnowledgeError.from_code("KB_GRAPH_CONFIG_INVALID") from exc
    return _success(
        request,
        data,
        "Successfully obtained knowledge graph information",
    )


@router.delete(
    "/{knowledge_id}/knowledge_graph",
    response_model=SuccessEnvelope[dict[str, str]],
    dependencies=[Depends(require_knowledge_action("rebuild_graph"))],
)
async def delete_knowledge_graph(
    request: Request,
    knowledge_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, str]]:
    async with runtime.database.async_session() as db:
        knowledge = await knowledge_service.get_knowledge(db, knowledge_id, principal)
        if knowledge is None:
            raise knowledge_service._not_found()
        snapshot = knowledge_service.knowledge_snapshot(knowledge)
    task_id = await graph_service.delete_graph(snapshot, TaskDispatcher(runtime=runtime))
    return _success(
        request,
        {"task_id": task_id},
        "Task accepted. Knowledge graph cleanup is being processed in the background.",
    )


@router.post(
    "/{knowledge_id}/knowledge_graph",
    response_model=SuccessEnvelope[dict[str, str]],
    dependencies=[Depends(require_knowledge_action("rebuild_graph"))],
)
async def rebuild_knowledge_graph(
    request: Request,
    knowledge_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, str]]:
    async with runtime.database.async_session() as db:
        knowledge = await knowledge_service.get_knowledge(db, knowledge_id, principal)
        if knowledge is None:
            raise knowledge_service._not_found()
        try:
            await graph_service.commit_evidence_pipeline(
                db,
                knowledge_id,
                principal.workspace_id,
            )
        except ValueError as exc:
            raise KnowledgeError.from_code("KB_GRAPH_CONFIG_INVALID") from exc

    redis = await runtime.redis.client()
    proposed_task_id = str(uuid.uuid4())
    claim = await claim_or_get_rebuild_job_async(
        redis,
        knowledge_id,
        proposed_task_id,
    )
    task_id = claim.task_id
    if claim.claimed:
        try:
            task_id = await TaskDispatcher(runtime=runtime).send(
                "app.core.rag.tasks.rebuild_evidence_graph_knowledge",
                args=[str(knowledge_id)],
                queue="graphrag_tasks",
                task_id=claim.task_id,
            )
        except Exception:
            try:
                await release_rebuild_job_async(redis, knowledge_id, claim.task_id)
            except Exception as release_exc:
                logger.error(
                    "Failed to release rebuild claim knowledge_id=%s error_type=%s",
                    knowledge_id,
                    type(release_exc).__name__,
                )
            raise
    return _success(
        request,
        {"task_id": task_id},
        "Task accepted. rebuild knowledge graph is being processed in the background.",
    )


@router.post(
    "/{knowledge_id}/sync",
    response_model=SuccessEnvelope[dict[str, str]],
    dependencies=[Depends(require_knowledge_action("sync"))],
)
async def sync_knowledge(
    request: Request,
    knowledge_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, str]]:
    async with runtime.database.async_session() as db:
        knowledge = await knowledge_service.get_knowledge(db, knowledge_id, principal)
        if knowledge is None:
            raise knowledge_service._not_found()
        configuration = await AsyncParserConfigurationRepository(db).get_effective_knowledge(
            knowledge_id
        )
        if configuration is None:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_PARSER_CONFIG_INVALID")
        require_sync_source(configuration)
    task_id = await dispatch_sync(TaskDispatcher(runtime=runtime), knowledge_id)
    return _success(
        request,
        {"task_id": task_id},
        "Task accepted. sync knowledge is being processed in the background.",
    )


@router.get(
    "/{kb_id}/qa/export",
    dependencies=[Depends(require_knowledge_action("export"))],
)
async def export_knowledge_qa_csv(
    kb_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> StreamingResponse:
    async with runtime.database.async_session() as db:
        knowledge = await knowledge_service.get_knowledge(db, kb_id, principal)
        if knowledge is None:
            raise knowledge_service._not_found()
        filename = make_qa_export_filename(knowledge.name)
    path = await write_knowledge_csv(runtime, kb_id)
    return StreamingResponse(
        iter_export_file(path),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
        background=BackgroundTask(cleanup_export_file, path),
    )


@router.post(
    "/{kb_id}/batch-download",
    dependencies=[Depends(require_knowledge_action("download"))],
)
async def kb_batch_download(
    kb_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    request_body: Annotated[
        KBBatchDownloadRequest,
        Body(default_factory=KBBatchDownloadRequest),
    ],
) -> StreamingResponse:
    async with runtime.database.async_session() as db:
        knowledge = await knowledge_service.get_knowledge(db, kb_id, principal)
        if knowledge is None:
            raise knowledge_service._not_found()
        result = await db.execute(
            select(File).where(
                File.kb_id == kb_id,
                File.file_role == FILE_ROLE_SOURCE,
                visible_file(),
                File.file_key.is_not(None),
                File.file_key != "",
            )
        )
        files = list(result.scalars().all())
        if not files:
            raise file_service._not_found("KB_KNOWLEDGE_DOWNLOAD_EMPTY")
        specs = [await file_service.get_qa_export_spec(db, file) for file in files]
        snapshots = [file_service.stored_file_snapshot(file) for file in files]
        knowledge_name = knowledge.name
    qa_exports = {}
    for file, spec in zip(snapshots, specs, strict=True):
        if spec is None:
            continue
        result = await write_document_export(
            runtime,
            spec.kb_id,
            spec.document_id,
            spec.file_ext,
        )
        if result:
            path, media_type = result
            qa_exports[file.file_key] = file_service.QAExportFile(
                path,
                spec.file_name,
                media_type,
            )
    entries = file_service.build_zip_arcnames(snapshots)
    zip_name = file_service.make_zip_filename(
        snapshots,
        request_body.zip_filename,
        base_name=knowledge_name,
    )
    return StreamingResponse(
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
