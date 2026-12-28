"""Knowledge document behavior migrated from the legacy async controller."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlalchemy import case, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.dependencies import Principal
from ..api.query_validation import parse_uuid_filter
from ..api.schemas.document import DocumentCreate, DocumentUpdate
from ..errors import KnowledgeError
from ..errors.mapping import map_storage_error
from ..models.owned import (
    FILE_ROLE_DERIVED_IMAGE,
    ChunkIndexBuild,
    Document,
    DocumentProcessingRun,
    File,
    Knowledge,
    KnowledgeMetadataBinding,
)
from ..parser_configuration import DocumentConfiguration, to_runtime
from ..parser_configuration.legacy import (
    document_configuration_from_legacy,
)
from ..rag.knowledge_graph import (
    GraphPipeline,
    GraphPipelineConfigError,
    is_graph_enabled,
    resolve_graph_pipeline,
)
from ..rag.parser_config import normalize_document_parser_config
from ..rag.vdb.snapshot import require_complete
from ..repositories import document as document_repository
from ..repositories.file import bindable_file
from ..repositories.parser_configuration import (
    AsyncParserConfigurationRepository,
    ParserConfigurationRepository,
    document_configuration,
    knowledge_configuration,
)
from ..repositories.wiki import read as wiki_read
from ..tasks.dispatch import TaskDispatcher, TaskNotPublishedError
from ..tasks.state import PARSE_CLAIM_PREFIX
from ..utils.datetime_utils import utcnow_naive
from . import file as file_service
from . import knowledge as knowledge_service
from .chunk_policy import (
    inherit_pending_chunking,
    inherited_configuration,
    validate_document_chunk_mode,
    with_inherited_method,
)
from .document_mutation_guard import (
    AsyncDocumentMutationGuard,
    DocumentMutationLeaseLost,
    async_document_mutation_guard,
)
from .knowledge_file_storage import KnowledgeFileStorage
from .legacy_projection import document_to_data as document_to_data
from .qa_export import collection_name_for_knowledge
from .write_validation import validate_write_fields

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..application.runtime import ProcessRuntime

PARSE_TASK_KEY = "doc:{doc_id}:parse_task"
PARSE_CANCEL_KEY = "doc:{doc_id}:parse_cancel"
PARSE_TASK_TTL = 7200
# 仅覆盖登记前的短暂占用。登记后由 DB 批次拒绝重复提交，确认发布后仍用原 TTL。
PARSE_CLAIM_TTL = 60
PARSE_CANCEL_TTL = 60
PARSE_TASK_NAME = "app.core.rag.tasks.parse_document"

_COMPARE_AND_DELETE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
""".strip()

_COMPARE_AND_RECORD = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    redis.call('set', KEYS[1], ARGV[2], 'EX', ARGV[3])
    return 1
end
return 0
""".strip()


def _not_found(code: str = "KB_DOCUMENT_NOT_FOUND") -> KnowledgeError:
    return KnowledgeError.from_code(code)


async def get_document(
    db: AsyncSession,
    document_id: uuid.UUID,
    principal: Principal,
    kb_id: uuid.UUID | None = None,
    *, include_deleting: bool = False,
) -> Document | None:
    return await document_repository.get_document_by_id_in_workspace_async(
        db,
        document_id,
        principal.workspace_id,
        kb_id,
        include_deleting=include_deleting,
    )


async def change_document_status(
    runtime: ProcessRuntime,
    knowledge_id: uuid.UUID,
    document_id: uuid.UUID,
    status: int,
) -> int:
    """Update ES recall metadata without rebuilding or re-embedding chunks."""
    async with runtime.database.async_session() as db:
        row = (
            await db.execute(
                select(
                    Knowledge.chunk_index_name,
                    ChunkIndexBuild.source_index,
                    ChunkIndexBuild.target_index,
                )
                .outerjoin(ChunkIndexBuild, ChunkIndexBuild.knowledge_id == Knowledge.id)
                .where(Knowledge.id == knowledge_id)
            )
        ).first()
    indexes = {
        value for value in (
            row[0] if row else None,
            row[1] if row else None,
            row[2] if row else None,
            collection_name_for_knowledge(knowledge_id),
        ) if value
    }
    client = await runtime.elasticsearch.client()
    updated = 0
    for index in sorted(indexes):
        if not await client.indices.exists(index=index):
            continue
        result = await client.update_by_query(
            index=index,
            query={"term": {"metadata.document_id": str(document_id)}},
            script={
                "source": (
                    "if (ctx._source.metadata == null) { ctx.op = 'noop'; } "
                    "else { def enabled = ctx._source.metadata.is_enabled; "
                    "if (enabled == null) { enabled = true; } "
                    "ctx._source.metadata.status = params.new_status == 1 && enabled ? 1 : 0; }"
                ),
                "params": {"new_status": int(status)},
            },
            conflicts="abort",
            refresh=True,
            wait_for_completion=True,
        )
        require_complete(result, "document_status")
        if result.get("failures"):
            raise RuntimeError("文档状态索引更新失败")
        updated += int(result.get("updated", 0))
    return updated


DocumentProjector = Callable[[Document, DocumentConfiguration | None], dict[str, Any]]


async def document_detail_data(
    db: AsyncSession, document: Document, principal: Principal,
    *, project: DocumentProjector = document_to_data,
) -> dict[str, Any]:
    if not document.chunk_policy_pending:
        return project(document, None)
    owner = await knowledge_service.get_knowledge(db, document.kb_id, principal)
    if owner is None:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
    preset = await inherited_configuration(db, owner.id, knowledge_configuration(owner))
    return project(document, inherit_pending_chunking(document_configuration(document), preset))


_FILE_EXTENSIONS = {
    "pdf": {"pdf"},
    "word": {"doc", "docx"},
    "markdown": {"md", "markdown"},
    "excel": {"xls", "xlsx", "csv"},
    "ppt": {"ppt", "pptx"},
    "text": {"txt", "json", "jsonl", "ldjson"},
    "image": {"png", "jpg", "jpeg", "gif", "webp"},
}


def _choices(value: str, allowed: set[str], field: str) -> set[str]:
    selected = {item.strip() for item in value.split(",")}
    if not selected <= allowed:
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR", status_code=422, diagnostic=f"query.{field}: invalid choice",
        )
    return selected


async def list_documents(
    db: AsyncSession,
    knowledge: Knowledge | None,
    principal: Principal,
    *,
    parent_id: uuid.UUID | None,
    page: int,
    pagesize: int,
    orderby: str | None,
    desc: bool,
    keywords: str | None,
    document_ids: str | None,
    include_wiki_count: bool = False,
    file_types: str | None = None,
    parse_statuses: str | None = None,
    sources: str | None = None,
    created_at_start: int | None = None,
    created_at_end: int | None = None,
    project: DocumentProjector = document_to_data,
) -> tuple[int, list[dict[str, Any]]]:
    if knowledge is None:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")

    kb_id = cast(uuid.UUID, knowledge.id)
    filters = [Document.kb_id == kb_id]
    if file_types:
        selected = _choices(file_types, _FILE_EXTENSIONS.keys() | {"other"}, "file_types")
        # Selecting "other" excludes just the named groups that were left unchecked.
        groups = _FILE_EXTENSIONS.keys() - selected if "other" in selected else selected
        extensions = [ext for group in groups for ext in _FILE_EXTENSIONS[group]]
        matches = func.lower(func.ltrim(Document.file_ext, ".")).in_(extensions)
        filters.append(~matches if "other" in selected else matches)
    if parse_statuses:
        statuses = _choices(
            parse_statuses, {"cancelled", "failed", "ready", "waiting", "processing"},
            "parse_statuses",
        )
        state = case(
            (Document.run == 2, "cancelled"),
            ((Document.run == 0) & (Document.progress < 0), "failed"),
            (Document.progress == 1, "ready"),
            (Document.progress == 0, "waiting"),
            else_="processing",
        )
        filters.append(state.in_(statuses))
    if created_at_start is not None and created_at_end is not None:
        if created_at_start >= created_at_end:
            raise KnowledgeError.from_code(
                "KB_VALIDATION_ERROR", status_code=422, diagnostic="query: invalid date range",
            )
    # The caller resolves local calendar boundaries. Storage uses naive UTC datetimes.
    epoch = datetime(1970, 1, 1)
    try:
        if created_at_start is not None:
            filters.append(Document.created_at >= epoch + timedelta(milliseconds=created_at_start))
        if created_at_end is not None:
            filters.append(Document.created_at < epoch + timedelta(milliseconds=created_at_end))
    except OverflowError as exc:
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR", status_code=422, diagnostic="query: invalid timestamp",
        ) from exc
    if parent_id is not None:
        await file_service.require_parent_folder(db, kb_id, parent_id, principal)
        files = select(File.id).where(File.parent_id == parent_id, File.kb_id == kb_id)
        filters.append(Document.file_id.in_(files))
    if keywords:
        filters.append(Document.file_name.ilike(f"%{keywords}%"))
    parsed_ids = parse_uuid_filter(document_ids, field="document_ids")
    if parsed_ids:
        filters.append(Document.id.in_(parsed_ids))
    if sources:
        origins = _choices(sources, {"space", "website", "third_party"}, "sources")
        if knowledge.source not in origins:
            return 0, []

    total, documents = await document_repository.get_documents_paginated_async(
        db,
        filters,
        page,
        pagesize,
        orderby,
        desc,
    )
    # 每页最多取一次继承配置，保持列表、详情和实际解析一致。
    preset = None
    if any(document.chunk_policy_pending for document in documents):
        preset = await inherited_configuration(db, kb_id, knowledge_configuration(knowledge))
    items = []
    for document in documents:
        effective = None
        if preset is not None and document.chunk_policy_pending:
            effective = inherit_pending_chunking(document_configuration(document), preset)
        items.append(project(document, effective))
    if include_wiki_count and documents:
        counts = await wiki_read.count_pages_by_document(
            db,
            {
                "kb_id": kb_id,
                "tenant_id": principal.tenant_id,
                "workspace_id": principal.workspace_id,
            },
            [document.id for document in documents],
        )
        for document, item in zip(documents, items, strict=True):
            item["wiki_count"] = counts.get(document.id, 0)
    return total, items


async def create_document(
    db: AsyncSession,
    create_data: DocumentCreate,
    principal: Principal,
) -> Document:
    try:
        parser_config = normalize_document_parser_config(create_data.parser_config)
    except (ValueError, GraphPipelineConfigError) as exc:
        raise KnowledgeError.from_code("KB_DOCUMENT_PARSER_CONFIG_INVALID") from exc
    validate_write_fields(create_data.model_dump(), integers=("file_size",))
    knowledge = await knowledge_service.get_knowledge(db, create_data.kb_id, principal)
    if knowledge is None:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
    if await db.scalar(bindable_file(create_data.kb_id, create_data.file_id)) is None:
        raise KnowledgeError.from_code("KB_FILE_NOT_FOUND")
    current_knowledge = knowledge_configuration(knowledge)
    configuration = document_configuration_from_legacy(parser_config, current_knowledge)
    await validate_document_chunk_mode(db, knowledge.id, current_knowledge, configuration)
    payload = create_data.model_copy(
        update={"created_by": principal.actor_id, "parser_config": parser_config}
    )
    return await document_repository.create_document_async(db, payload)


@dataclass(frozen=True)
class DocumentUpdatePlan:
    document_id: uuid.UUID
    knowledge_id: uuid.UUID
    update_fields: dict[str, Any]
    status_changed: bool
    existing_chunk_method: str | None = None
    pending_parent_child: bool | None = None
    cancel_requested: bool = False
    expected_batch: str | None = None


_EDITABLE_FIELDS = frozenset({"file_name", "file_meta", "parser_id", "parser_config", "status"})


def _validate_document_update(document: Document, fields: dict[str, Any]) -> bool:
    """原件不可换绑。仅 run=2 表示取消，旧详情中的任务状态不写回。"""
    if "file_id" in fields and fields["file_id"] != document.file_id:
        raise KnowledgeError.from_code("KB_DOCUMENT_FILE_IMMUTABLE")
    run = fields.get("run", document.run)
    if run == document.run or run in (0, 1):
        return False
    if run != 2:
        raise KnowledgeError.from_code("KB_DOCUMENT_READ_ONLY_FIELD", params={"field_name": "run"})
    queued = document.active_batch_id and document.run == 0 and document.progress == 0
    if document.run != 1 and not queued:
        raise KnowledgeError.from_code("KB_CONFLICT", diagnostic="no cancellable task")
    return True


async def prepare_document_update(
    db: AsyncSession,
    document_id: uuid.UUID,
    update_data: DocumentUpdate,
    principal: Principal,
) -> DocumentUpdatePlan:
    document = await get_document(db, document_id, principal)
    if document is None:
        raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
    knowledge = await knowledge_service.get_knowledge(db, document.kb_id, principal)
    if knowledge is None:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")

    # 旧客户端可能回传已过期的进度、计数和文件属性，只处理可编辑字段及受保护的操作。
    update_fields = update_data.model_dump(
        exclude_unset=True, include=_EDITABLE_FIELDS | {"file_id", "run"}
    )
    cancel_requested = _validate_document_update(document, update_fields)

    current_knowledge = knowledge_configuration(knowledge)
    existing_chunk_method = None
    preset = None
    if "parser_config" in update_fields:
        parser_config = update_fields["parser_config"]
        if not isinstance(parser_config, dict):
            raise KnowledgeError.from_code(
                "KB_PARSER_CONFIG_OBJECT_REQUIRED",
            )
        try:
            parser_config = normalize_document_parser_config(parser_config)
        except (ValueError, GraphPipelineConfigError) as exc:
            raise KnowledgeError.from_code("KB_DOCUMENT_PARSER_CONFIG_INVALID") from exc
        current_document = document_configuration(document)
        initial = current_document
        if document.chunk_policy_pending:
            preset = await inherited_configuration(db, knowledge.id, current_knowledge)
            initial = inherit_pending_chunking(current_document, preset)
        next_document = document_configuration_from_legacy(
            parser_config, current_knowledge, current=initial
        )
        # 只保存客户端提交的字段，应用时基于最新文档重算，防止覆盖并发确认的参数。
        update_fields["parser_config"] = parser_config
        await validate_document_chunk_mode(
            db, knowledge.id, current_knowledge, next_document,
            current=None if document.chunk_policy_pending else current_document,
        )
        if current_knowledge.chunk_method is not None and (
            (current_knowledge.chunk_method == "parent_child")
            != (current_document.chunk_method == "parent_child")
        ):
            existing_chunk_method = current_document.chunk_method

    validate_write_fields(
        update_fields,
        integers=("run", "status"),
        non_nullable=("file_id", "file_name", "file_meta", "parser_id", "run", "status"),
    )
    status_changed = (
        "status" in update_fields and update_fields["status"] != document.status
    )
    return DocumentUpdatePlan(
        document_id=document.id,
        knowledge_id=document.kb_id,
        update_fields=update_fields,
        status_changed=status_changed,
        existing_chunk_method=existing_chunk_method,
        pending_parent_child=(
            preset.chunk_method == "parent_child" if preset and preset.chunk_method else None
        ),
        cancel_requested=cancel_requested,
        expected_batch=document.active_batch_id,
    )


class DocumentLockConflict(KnowledgeError):
    """文档启停重试耗尽，调用方需恢复已更新的索引。"""


async def apply_document_update(
    db: AsyncSession,
    plan: DocumentUpdatePlan,
    principal: Principal,
    *,
    guard: AsyncDocumentMutationGuard | None = None,
) -> tuple[Document, list[str | dict[str, str]], dict | None, dict[str, Any]]:
    for delay in (0, 0.03, 0.1, 0.2):
        if delay:
            await asyncio.sleep(delay)
        document = await get_document(db, plan.document_id, principal, plan.knowledge_id)
        if document is None:
            raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
        knowledge = await knowledge_service.get_knowledge(db, plan.knowledge_id, principal)
        if knowledge is None:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")

        knowledge = (await db.execute(
            select(Knowledge).where(Knowledge.id == knowledge.id)
            .with_for_update().execution_options(populate_existing=True)
        )).scalar_one()
        if "status" not in plan.update_fields:
            await db.refresh(document, with_for_update=True)
            break
        document = await db.get(
            Document, plan.document_id, with_for_update={"skip_locked": True},
            populate_existing=True,
        )
        if document is not None:
            break
        # 删除持文档锁时，统计触发器还需写库行。先释放库锁，再重试最多三次。
        await db.rollback()
    else:
        raise DocumentLockConflict.from_code("KB_CONFLICT")
    if document.chunks_delete_requested_at is not None:
        raise _not_found()
    cancel = _validate_document_update(document, plan.update_fields)
    if cancel != plan.cancel_requested or (
        cancel and document.active_batch_id != plan.expected_batch
    ):
        raise KnowledgeError.from_code("KB_CONFLICT", diagnostic="task changed before cancellation")
    parser_config = plan.update_fields.get("parser_config")
    if parser_config is not None:
        current_knowledge = knowledge_configuration(knowledge)
        current_document = document_configuration(document)
        initial = current_document
        if document.chunk_policy_pending:
            preset = with_inherited_method(current_knowledge, {plan.pending_parent_child})
            initial = inherit_pending_chunking(current_document, preset)
        next_document = document_configuration_from_legacy(
            parser_config, current_knowledge, current=initial
        )
        # Only preserve a mismatch that existed when this request was prepared;
        # a concurrent first-document update must still recheck the KB's mode.
        if current_knowledge.chunk_method is not None:
            await validate_document_chunk_mode(
                db, knowledge.id, current_knowledge, next_document,
                current=(
                    current_document
                    if not document.chunk_policy_pending
                    and plan.existing_chunk_method == current_document.chunk_method
                    else None
                ),
            )
        repository = AsyncParserConfigurationRepository(db)
        # 仅改解析器等非分块参数时，保留首次选组的机会。
        selects_group = any(
            parser_config.get(key) is not None for key in (
                "parent_child_mode", "parent_chunk_mode", "chunk_token_num", "delimiter",
                "chunk_overlap", "parent_chunk_token_num", "parent_chunk_delimiter",
                "auto_questions", "doc_type",
            )
        )
        if current_knowledge.chunk_method is None and selects_group and (
            document.chunk_policy_pending
            or current_document.chunk_method != next_document.chunk_method
        ):
            await db.run_sync(
                lambda session: ParserConfigurationRepository(session).confirm_chunk_method(
                    knowledge, next_document,
                )
            )
        await repository.write_document(plan.knowledge_id, document, lambda _: next_document)
        if knowledge_configuration(knowledge).chunk_method is not None:
            document.chunk_policy_pending = False
    graph_config = to_runtime(knowledge_configuration(knowledge))
    for name in _EDITABLE_FIELDS.intersection(plan.update_fields) - {"parser_config"}:
        setattr(document, name, plan.update_fields[name])
    if cancel:
        document.run = 2
    if not cancel and not _EDITABLE_FIELDS.intersection(plan.update_fields):
        return document, [], None, graph_config
    await db.flush()

    wiki_pages = []
    wiki_delivery = None
    if cancel:
        from ..repositories.wiki.state import cancel as cancel_wiki
        from .chunk_batches import cancel_batch

        await db.run_sync(cancel_batch, document)

        wiki_pages = await db.run_sync(
            lambda session: cancel_wiki(session, knowledge.id, document.id)
        )
    if "status" in plan.update_fields:
        from ..models.owned import Chunk
        from ..repositories.chunks import chunk_rows

        for row in await db.scalars(chunk_rows(document.id).where(
            Chunk.deleted.is_(False),
        ).order_by(Chunk.chunk_id).with_for_update()):
            desired = int(document.status == 1 and row.is_enabled)
            row.status = desired
    document.updated_at = utcnow_naive()
    try:
        if guard is not None:
            await db.flush()
            await guard.ensure_owned()
        await db.commit()
        await db.refresh(document)
        return document, wiki_pages, wiki_delivery, graph_config
    except Exception:
        await db.rollback()
        raise


async def delete_document_search_data(
    client: Any,
    knowledge_id: uuid.UUID,
    document_id: uuid.UUID,
    *, keep_projection_markers: bool = False, index_name: str | None = None,
) -> int:
    index = index_name or collection_name_for_knowledge(knowledge_id)
    if not await client.indices.exists(index=index):
        return 0
    refresh_result = await client.indices.refresh(index=index)
    if refresh_result.get("_shards", {}).get("failed", 0):
        raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE", http_status_override=500)
    query = {"bool": {"filter": [{"term": {"metadata.document_id": str(document_id)}}]}}
    if keep_projection_markers:
        query["bool"]["must_not"] = [{"term": {"projection_deleted": True}}]
    result = await client.delete_by_query(
        index=index,
        query=query,
        refresh=True,
        conflicts="abort",
        wait_for_completion=True,
    )
    failures = result.get("failures") or []
    if result.get("timed_out") or failures or result.get("_shards", {}).get("failed", 0):
        raise KnowledgeError.from_code(
            "KB_SEARCH_UNAVAILABLE",
            http_status_override=503 if result.get("timed_out") else 500,
        )
    deleted = int(result.get("deleted", 0))
    logger.info(
        "Document search data deleted: knowledge=%s document=%s deleted=%s",
        knowledge_id,
        document_id,
        deleted,
    )
    return deleted


async def dispatch_document_graph_sync(
    dispatcher: TaskDispatcher,
    knowledge_id: uuid.UUID,
    document_id: uuid.UUID,
    parser_config: dict[str, Any] | None,
    *,
    dispatch_legacy: bool = False,
    document_deleted: bool = False,
) -> str | None:
    if not is_graph_enabled(parser_config):
        return None
    pipeline = resolve_graph_pipeline(parser_config)
    if pipeline is GraphPipeline.LEGACY:
        logger.warning(
            "Legacy graph document sync removed; skipping: knowledge=%s document=%s",
            knowledge_id,
            document_id,
        )
        return None
    args: list[Any] = [str(knowledge_id), str(document_id)]
    if document_deleted:
        args.append(True)
    return await dispatcher.send(
        "app.core.rag.tasks.sync_evidence_graph_document",
        args=args,
        queue="graphrag_tasks",
    )


@dataclass(frozen=True)
class ParseDocumentSnapshot:
    document_id: uuid.UUID
    file_key: str
    file_name: str
    qa_knowledge_id: uuid.UUID | None = None
    reserved_task_id: str | None = None
    operation: Literal["upload", "reparse", "switch"] = "reparse"


@dataclass
class ParseDispatchResult:
    """Publication facts, separate from the legacy task-id placeholder contract."""

    task_id: str | None = None
    dispatched: bool = False
    claim_value: str | None = None
    publication: Literal["not_attempted", "not_published", "published", "unknown"] = "not_attempted"
    error: Exception | None = dataclass_field(default=None, repr=False)

    @property
    def legacy_task_id(self) -> str:
        if self.claim_value and self.claim_value.startswith(PARSE_CLAIM_PREFIX):
            return "CLAIMED"
        return self.task_id or self.claim_value or "unknown"


def _real_parse_task_id(value: str) -> str | None:
    return (value if value and value not in {"CLAIMED", "unknown"}
            and not value.startswith(PARSE_CLAIM_PREFIX) else None)


async def _release_parse_claim(
    redis: Any, task_key: str, claim_value: str = "CLAIMED",
) -> None:
    if hasattr(redis, "eval"):
        await redis.eval(_COMPARE_AND_DELETE, 1, task_key, claim_value)
        return
    if await redis.get(task_key) == claim_value:
        await redis.delete(task_key)


async def _dispatch_state(runtime: ProcessRuntime, doc_id: uuid.UUID):
    """只读批次归属，释放数据库连接后再访问 Redis。发送前仍通过文档锁复核。"""
    run = DocumentProcessingRun
    async with runtime.database.async_session() as db:
        return (await db.execute(
            select(
                Document.active_batch_id, Document.last_completed_batch_id,
                Document.active_batch_sealed_at, Document.active_batch_mode, Document.progress,
                run.task_status, run.document_status,
            )
            .outerjoin(run, (run.document_id == Document.id)
                       & (run.source_batch_id == Document.active_batch_id))
            .where(Document.id == doc_id, Document.chunks_delete_requested_at.is_(None))
        )).one_or_none()


async def _claim_publication(runtime, redis, snapshot, key, value, result) -> bool:
    """占用不存在时直接领取。只对已核实的旧占用做比较替换，不删除新任务的令牌。"""
    reserved = snapshot.reserved_task_id
    ttl = PARSE_CLAIM_TTL if value.startswith(PARSE_CLAIM_PREFIX) else PARSE_TASK_TTL
    for _ in range(3):
        if await redis.set(key, value, ex=ttl, nx=True):
            return True
        owner = await redis.get(key)
        if not owner:
            continue
        if isinstance(owner, bytes):
            owner = owner.decode()
        result.claim_value = owner
        result.task_id = _real_parse_task_id(owner)
        state = await _dispatch_state(runtime, snapshot.document_id)
        if not state:
            raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
        batch = state.active_batch_id
        task = owner.removeprefix(PARSE_CLAIM_PREFIX)
        if state.task_status == "dispatch_unknown":
            result.task_id = batch.partition(":")[2]
            if state.progress < 0 or owner != PARSE_CLAIM_PREFIX + result.task_id:
                result.publication = "unknown"
            return False
        if reserved:
            kind = "qa" if snapshot.qa_knowledge_id else "parse"
            if batch != f"{kind}:{reserved}" or state.task_status != "reserved":
                return False
            if owner == value:
                # 已预留、尚未开始投递。并发发布者由同一轮次的状态转换选出一个。
                return True
        else:
            old_batch = batch or state.last_completed_batch_id
            finished = (
                (not batch and state.last_completed_batch_id)
                or state.document_status in ("failed", "cancelled")
                or (state.active_batch_mode == "replace" and state.active_batch_sealed_at)
            )
            if not finished or not old_batch or old_batch.partition(":")[2] != task:
                return False
        if await redis.eval(_COMPARE_AND_RECORD, 1, key, owner, value, ttl):
            result.task_id = None
            return True
    result.publication = "unknown"
    return False


async def claim_and_dispatch_parse(
    runtime: ProcessRuntime,
    dispatcher: TaskDispatcher,
    snapshot: ParseDocumentSnapshot,
    *,
    preserve_unknown: bool = False,
) -> ParseDispatchResult:
    """V2 observes failures and retains uncertain claims; legacy callers still raise."""
    result = await dispatch_parse_result(
        runtime, dispatcher, snapshot, preserve_unknown=preserve_unknown,
    )
    if result.error is not None and not preserve_unknown:
        raise result.error
    return result


async def dispatch_parse_result(
    runtime: ProcessRuntime,
    dispatcher: TaskDispatcher,
    snapshot: ParseDocumentSnapshot,
    *,
    preserve_unknown: bool = False,
) -> ParseDispatchResult:
    """Observe dispatch without changing the legacy claim/failure side effects."""
    result = ParseDispatchResult()
    try:
        if preserve_unknown and snapshot.operation == "reparse" and not snapshot.reserved_task_id:
            state = await _dispatch_state(runtime, snapshot.document_id)
            if state and state.task_status == "reserved":
                kind, _, current = state.active_batch_id.partition(":")
                if kind != ("qa" if snapshot.qa_knowledge_id else "parse"):
                    raise KnowledgeError.from_code("KB_CONFLICT")
                snapshot = replace(snapshot, reserved_task_id=current, operation="switch")
        redis = await runtime.redis.client()
        task_key = PARSE_TASK_KEY.format(doc_id=snapshot.document_id)
        proposed_task_id = snapshot.reserved_task_id or (
            str(uuid.uuid4()) if preserve_unknown else None
        )
        claim_value = PARSE_CLAIM_PREFIX + proposed_task_id if proposed_task_id else "CLAIMED"
        if not await _claim_publication(runtime, redis, snapshot, task_key, claim_value, result):
            return result
        result.claim_value = claim_value
        try:
            result.publication = "unknown"
            try:
                publish_options: dict[str, Any] = (
                    {"connect_before_publish": True, "task_id": proposed_task_id}
                    if preserve_unknown else {}
                )
                if snapshot.reserved_task_id:
                    publish_options["reserved_batch"] = True
                if isinstance(dispatcher, TaskDispatcher):
                    publish_options["operation"] = snapshot.operation
                if snapshot.qa_knowledge_id is not None:
                    task_id = await dispatcher.send(
                        "app.core.rag.tasks.import_qa_chunks",
                        args=[str(snapshot.qa_knowledge_id), str(snapshot.document_id),
                              snapshot.file_name],
                        kwargs={"file_key": snapshot.file_key, "clear_parse_task": True},
                        queue="qa_import",
                        **publish_options,
                    )
                else:
                    task_id = await dispatcher.send(
                        PARSE_TASK_NAME,
                        args=[snapshot.file_key, snapshot.document_id, snapshot.file_name],
                        queue="document_tasks",
                        **publish_options,
                    )
            except KnowledgeError as exc:
                from .chunk_batches import BatchInProgress

                if preserve_unknown and isinstance(exc, BatchInProgress):
                    result.publication = "unknown" if exc.uncertain else "not_attempted"
                    result.task_id = result.claim_value = exc.task_id
                    if exc.task_id != proposed_task_id:
                        await _release_parse_claim(redis, task_key, claim_value)
                    return result
                if not isinstance(exc, TaskNotPublishedError) and exc.code not in {
                    "KB_CONFLICT", "KB_DOCUMENT_NOT_FOUND",
                }:
                    raise
                result.publication = "not_published"
                raise
        except Exception:
            if preserve_unknown and result.publication == "unknown":
                # The broker may have accepted the message. Keep the claim until
                # the worker clears it or its lease expires; never auto-resubmit.
                raise
            await _release_parse_claim(redis, task_key, claim_value)
            raise
        result.task_id = _real_parse_task_id(task_id)
        result.claim_value = task_id
        result.dispatched = True
        result.publication = "published"
        try:
            if preserve_unknown and hasattr(redis, "eval"):
                await redis.eval(
                    _COMPARE_AND_RECORD, 1, task_key, claim_value, task_id, PARSE_TASK_TTL,
                )
            elif not preserve_unknown or await redis.get(task_key) == claim_value:
                await redis.set(task_key, task_id, ex=PARSE_TASK_TTL)
        except Exception as exc:
            logger.warning("消息已提交，Redis 确认未更新 task_id=%s cause=%s",
                           task_id, type(exc).__name__)
    except Exception as exc:
        result.error = exc
    return result


@dataclass(frozen=True)
class DocumentDeletionSnapshot:
    document_id: uuid.UUID
    knowledge_id: uuid.UUID
    parser_config: dict[str, Any]
    storage_keys: tuple[str, ...]
    file_ids: tuple[uuid.UUID, ...] = ()


async def prepare_document_deletion(
    db: AsyncSession,
    document_id: uuid.UUID,
    principal: Principal,
) -> uuid.UUID:
    document = await get_document(db, document_id, principal, include_deleting=True)
    if document is None:
        raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
    knowledge = await knowledge_service.get_knowledge(db, document.kb_id, principal)
    if knowledge is None:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
    return document.kb_id


async def build_document_deletion_snapshot(
    db: AsyncSession, document: Document, knowledge: Knowledge
) -> DocumentDeletionSnapshot:
    file_result = await db.execute(
        select(File).where(File.id == document.file_id, File.kb_id == document.kb_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    source_file = file_result.scalars().first()
    files = [source_file] if source_file is not None else []
    if source_file is not None and source_file.file_ext == "folder":
        child_result = await db.execute(
            select(File).where(
                File.parent_id == source_file.id,
                File.kb_id == document.kb_id,
            )
        )
        files.extend(child_result.scalars().all())
    derived_result = await db.execute(
        select(File).where(
            File.source_document_id == document.id,
            File.file_role == FILE_ROLE_DERIVED_IMAGE,
        )
    )
    files.extend(derived_result.scalars().all())
    if files:
        shared = set(await db.scalars(select(Document.file_id).where(
            Document.id != document.id, Document.file_id.in_([f.id for f in files]),
        )))
        files = [f for f in files if f.id not in shared]
    return DocumentDeletionSnapshot(
        document_id=document.id,
        knowledge_id=document.kb_id,
        parser_config=to_runtime(knowledge_configuration(knowledge)),
        storage_keys=tuple(file.file_key for file in files if file.file_key),
        file_ids=tuple(file.id for file in files),
    )


async def delete_document_records(
    db: AsyncSession,
    snapshot: DocumentDeletionSnapshot,
    *, token: uuid.UUID,
) -> list[str | dict[str, str]]:
    try:
        from ..repositories.wiki.state import withdraw

        wiki_pages = await db.run_sync(lambda session: withdraw(
            session, snapshot.knowledge_id, snapshot.document_id, hard_delete=True
        ))
        if snapshot.file_ids:
            await db.execute(delete(File).where(File.id.in_(snapshot.file_ids)))
        await db.execute(
            delete(KnowledgeMetadataBinding).where(
                KnowledgeMetadataBinding.document_id == snapshot.document_id
            )
        )
        from ..models.owned import Chunk, ChunkCleanup
        from ..repositories.chunks import database_now

        # 撤下、物理清理和完成确认同一事务；旧执行者不能抢先提交。
        job = await db.scalar(select(ChunkCleanup).where(
            ChunkCleanup.document_id == snapshot.document_id,
            ChunkCleanup.knowledge_id == snapshot.knowledge_id,
            ChunkCleanup.lease_token == token,
            ChunkCleanup.completed_at.is_(None),
            ChunkCleanup.lease_expires_at > database_now(),
        ).with_for_update())
        if job is None:
            raise KnowledgeError.from_code("KB_CONFLICT")
        job.stage = "done"
        job.completed_at = utcnow_naive()
        job.error_type = job.next_at = job.lease_token = job.lease_expires_at = None
        await db.execute(delete(Chunk).where(Chunk.document_id == snapshot.document_id))
        await db.execute(delete(Document).where(Document.id == snapshot.document_id))
        await db.commit()
        return wiki_pages
    except Exception:
        await db.rollback()
        raise


async def delete_document_resources(
    snapshot: DocumentDeletionSnapshot,
    *,
    redis: Any,
    dispatcher: TaskDispatcher,
    storage: KnowledgeFileStorage,
    delete_search: Callable[[], Awaitable[Any]],
    delete_records: Callable[[DocumentDeletionSnapshot], Awaitable[None]],
    refresh_assets: Callable[[], Awaitable[DocumentDeletionSnapshot]],
) -> None:
    task_key = PARSE_TASK_KEY.format(doc_id=snapshot.document_id)
    task_id = await redis.get(task_key)
    if task_id and task_id != "CLAIMED":
        await dispatcher.revoke(str(task_id))
    await redis.set(
        PARSE_CANCEL_KEY.format(doc_id=snapshot.document_id),
        "1",
        # Cover the existing parse-task lifetime while storage cleanup runs.
        ex=PARSE_TASK_TTL,
    )
    storage_cleaned = False
    records_deleted = False
    try:
        await redis.delete(task_key)

        async with async_document_mutation_guard(redis, snapshot.document_id) as guard:
            snapshot = await refresh_assets()
            await guard.ensure_owned()
            await delete_search()
            await guard.ensure_owned()
            storage_failure: KnowledgeError | None = None
            for storage_key in snapshot.storage_keys:
                try:
                    await storage.delete(storage_key)
                except Exception as exc:
                    mapped = map_storage_error(exc)
                    if storage_failure is None or mapped.http_status_override == 500:
                        storage_failure = mapped
                    logger.warning(
                        "删除文档存储对象失败 document_id=%s key=%s "
                        "error_type=%s stage=delete_storage",
                        snapshot.document_id, storage_key, type(exc).__name__, exc_info=True,
                    )
            if storage_failure is not None:
                raise KnowledgeError.from_code(
                    "KB_STORAGE_UNAVAILABLE",
                    http_status_override=storage_failure.http_status_override,
                ) from storage_failure
            storage_cleaned = True
            # Retain the refreshed asset keys until storage cleanup succeeds,
            # while keeping ES mutations fenced until the database commit.
            await guard.ensure_owned()
            await delete_records(snapshot)
            records_deleted = True
            await guard.ensure_owned()
    except (TimeoutError, DocumentMutationLeaseLost) as exc:
        if storage_cleaned:
            # Storage deletion is irreversible. Once it succeeded, reacquire
            # the lease and finish the matching durable deletion if possible.
            try:
                async with async_document_mutation_guard(redis, snapshot.document_id) as guard:
                    await guard.ensure_owned()
                    await delete_search()
                    await guard.ensure_owned()
                    if not records_deleted:
                        await delete_records(snapshot)
                    await guard.ensure_owned()
                return
            except Exception as recovery_exc:
                logger.warning(
                    "Document deletion recovery failed: document=%s error_type=%s",
                    snapshot.document_id,
                    type(recovery_exc).__name__,
                )
                raise KnowledgeError.from_code(
                    "KB_SEARCH_UNAVAILABLE",
                    http_status_override=503 if isinstance(
                        recovery_exc, (TimeoutError, DocumentMutationLeaseLost)
                    ) else 500,
                ) from recovery_exc
        raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE", http_status_override=503) from exc
    finally:
        # Retain the normal short grace period after success or failure.
        try:
            await redis.expire(
                PARSE_CANCEL_KEY.format(doc_id=snapshot.document_id), PARSE_CANCEL_TTL
            )
        except Exception as exc:
            logger.warning(
                "Failed to shorten document cancellation expiry: document=%s error_type=%s",
                snapshot.document_id,
                type(exc).__name__,
            )


__all__ = [
    "DocumentDeletionSnapshot",
    "DocumentUpdatePlan",
    "PARSE_CANCEL_KEY",
    "PARSE_CANCEL_TTL",
    "PARSE_TASK_KEY",
    "PARSE_TASK_TTL",
    "ParseDispatchResult",
    "ParseDocumentSnapshot",
    "apply_document_update",
    "change_document_status",
    "claim_and_dispatch_parse",
    "create_document",
    "delete_document_records",
    "delete_document_resources",
    "delete_document_search_data",
    "dispatch_document_graph_sync",
    "document_to_data",
    "get_document",
    "list_documents",
    "prepare_document_deletion",
    "prepare_document_update",
]
