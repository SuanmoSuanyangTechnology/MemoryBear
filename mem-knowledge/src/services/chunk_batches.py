"""解析、重解析与 QA 导入共用的 PG 批次生命周期。"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import batched

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..models.owned import FILE_ROLE_SOURCE, Chunk, Document, File, Knowledge
from ..processing import state as processing
from ..rag.models.chunk import DocumentChunk
from ..repositories.chunks import (
    BatchSuperseded,
    ChunkData,
    InvalidChunk,
    check_relations,
    chunk_rows,
    document_for_update,
    edit_batch_id,
    insert_chunk,
    outstanding,
    require_chunk_type,
    retire,
    settle_count,
)
from ..repositories.document import DocumentBatchScope
from ..tasks.dispatch import BatchRechunkQAError, TaskNotPublishedError
from ..utils.datetime_utils import utcnow_naive
from ..utils.progress import add_progress, progress_line
from ..utils.progress_errors import failure, model_advice, update_retry
from .chunk_online import before_batch


def batch_identity(kind: str, task_id: str) -> str:
    return f"{kind}:{task_id}"


def set_batch(document: Document, batch: str, mode: str) -> None:
    document.active_batch_id = batch
    document.active_batch_mode = mode
    document.active_batch_sealed_at = None
    document.active_batch_handoffs = []
    document.progress = 0.0
    document.progress_msg = progress_line("正在排队，等待处理")
    document.run = 0
    document.process_duration = 0.0


def _retire_batch_rows(db: Session, document: Document, batch: str) -> None:
    for row in db.scalars(
        chunk_rows(document.id)
        .where(Chunk.batch_id == batch, Chunk.deleted.is_(False))
        .order_by(Chunk.chunk_id)
        .with_for_update()
    ):
        if retire(row) and row.index_status == "not_required":
            settle_count(document, row)


def processing_busy(run: int | None, batch: str | None, progress: float | None) -> bool:
    return run == 1 or (batch is not None and (progress is None or progress >= 0))


class BatchInProgress(KnowledgeError):
    """来源仍在排队或解析，重复请求复用原任务。"""

    def __init__(self, batch: str | None, *, uncertain: bool = False):
        super().__init__(code="KB_CONFLICT", diagnostic="document busy")
        self.task_id = batch.partition(":")[2] if batch else None
        self.uncertain = uncertain


def register_batch(
    runtime: ProcessRuntime, document_id: uuid.UUID, batch: str, mode: str,
    *, existing_document: bool = False, trace: tuple[str, str] | None = None,
    reserved: bool = False, publishing: bool = False,
    rechunk_scope: DocumentBatchScope | None = None,
) -> tuple[processing.Run | None, tuple[str, str] | None]:
    """返回登记的轮次；批量重新解析同时返回锁内复核的存储键和文件名。"""
    try:
        if rechunk_scope is None or document_id not in rechunk_scope.initialized_ids:
            before_batch(runtime, document_id, pickup=True)
    except KnowledgeError as exc:
        if rechunk_scope is None or exc.code == "KB_DOCUMENT_NOT_FOUND":
            raise
        # Legacy index preparation failed before publication, not a busy document.
        raise TaskNotPublishedError() from exc
    with runtime.database.sync_session() as db, db.begin():
        doc_type = None
        if rechunk_scope is None:
            document = document_for_update(db, document_id)
        else:
            row = rechunk_scope.lock_rechunk_document(db, document_id)
            if row is None:
                raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
            document, doc_type = row
        if document is None or document.chunks_delete_requested_at is not None:
            raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
        if doc_type == "qa":
            raise BatchRechunkQAError()
        if batch.startswith("qa:"):
            require_chunk_type(document, "qa")
        if reserved:
            # 换模型事务已指定新批次。迟到的派发不能接管后一次切换或手工重解析。
            if (document.active_batch_id != batch or document.status != 1
                    or document.run != 0 or document.progress != 0
                    or document.active_batch_mode != "replace" or mode != "replace"):
                raise KnowledgeError.from_code("KB_CONFLICT", diagnostic="reparse superseded")
            run = processing.claim_reserved(db, document, batch, trace)
            if not run:
                raise BatchInProgress(batch)
            return run, None
        if batch in {document.active_batch_id, document.last_completed_batch_id}:
            if publishing:
                raise BatchInProgress(batch)
            return None, None
        if publishing and document.active_batch_id and document.run == 0:
            # Redis 占用到期也不代表消息未送达。
            current = processing.active_run(db, document)
            if current and current.task_status == "dispatch_unknown":
                raise BatchInProgress(document.active_batch_id, uncertain=True)
        # 来源已封口后只剩索引或后处理。整篇替换可以开启新轮次，禁止抢占追加写。
        busy = processing_busy(document.run, document.active_batch_id, document.progress)
        if mode == "replace":
            sealed = (document.active_batch_mode == "replace"
                      and document.active_batch_sealed_at is not None)
            completed = (document.active_batch_id is None
                         and document.last_completed_batch_id is not None)
            if busy and (rechunk_scope is not None or not (sealed or completed)):
                raise BatchInProgress(document.active_batch_id)
        elif (
            busy or document.pending_handoffs
            or (mode == "append" and (document.run == 2 or document.active_batch_id))
            or (existing_document and document.progress != 1)
        ):
            raise KnowledgeError.from_code("KB_CONFLICT", diagnostic="document busy")
        run = None
        if not existing_document:
            run = processing.register(db, document, batch, trace=trace, publishing=publishing)
        set_batch(document, batch, mode)
        if rechunk_scope is None:
            return run, None
        # 等待文档锁期间来源同步可能已替换原件。复核库状态时一并读取最新派发参数。
        db.flush()
        source = db.execute(
            select(File.file_key, File.file_name).where(
                File.id == document.file_id,
                File.kb_id == rechunk_scope.library_query().scalar_subquery(),
                File.file_role == FILE_ROLE_SOURCE, File.file_ext != "folder",
            )
        ).one_or_none()
        if source is None or not source.file_key or not source.file_key.strip():
            raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
        return run, (source.file_key, source.file_name)


def dispatch_failed(
    runtime: ProcessRuntime, document_id: uuid.UUID, batch: str, *, unpublished: bool,
    restore_ready: bool = False, reserved_only: bool = False, record_code: bool = False,
) -> None:
    """发布失败只能修改自己的排队状态，不干扰先到的 Worker 或后续任务。"""
    with runtime.database.sync_session() as db, db.begin():
        document = document_for_update(db, document_id)
        if (document is None or document.active_batch_id != batch or document.run != 0
                or document.active_batch_sealed_at or document.chunks_delete_requested_at):
            return
        if reserved_only:
            run = processing.active_run(db, document)
            if not run or run.task_status != "reserved":
                return
        document.progress = -1.0
        if record_code:
            reason = "KB_TASK_DISPATCH_FAILED" if unpublished else "KB_TASK_DISPATCH_UNKNOWN"
        else:
            reason = (
                "未能开始处理，请稍后重试。如问题持续，请联系管理员" if unpublished
                else "暂时无法确认任务是否已提交，请稍后刷新，避免重复提交"
            )
        document.progress_msg = progress_line(reason)
        processing.dispatch_error(db, document, batch, unpublished)
        if unpublished:
            document.active_batch_id = None
            document.active_batch_mode = None
            if restore_ready:
                document.progress = 1.0


@dataclass(frozen=True)
class BatchStart:
    wiki: bool
    attempt: processing.Attempt | None = None


def start_batch(
    runtime: ProcessRuntime, document_id: uuid.UUID, batch: str, mode: str, message: str
) -> BatchStart | None:
    from .wiki.source import _source_start

    before_batch(runtime, document_id, pickup=True)

    with runtime.database.sync_session() as db, db.begin():
        kb_id = db.scalar(select(Document.kb_id).where(Document.id == document_id))
        if kb_id is None or db.get(Knowledge, kb_id, with_for_update=True) is None:
            raise BatchSuperseded
        document = document_for_update(db, document_id)
        if document is None or document.chunks_delete_requested_at is not None or document.run == 2:
            raise BatchSuperseded
        if batch.startswith("qa:"):
            require_chunk_type(document, "qa")
        if document.last_completed_batch_id == batch:
            return None
        if document.active_batch_id is None:
            # 仅允许从未登记过轮次的旧消息接管。新批次派发失败后不允许旧消息复活。
            if (document.last_completed_batch_id is not None or document.progress == 1
                    or processing.has_run(db, document_id)):
                raise BatchSuperseded
            set_batch(document, batch, mode)
        if document.active_batch_id != batch:
            raise BatchSuperseded
        if document.active_batch_sealed_at is not None:
            # 重投同一个已封口的任务时只补失败的修订，不能重解析或重复追加 QA。
            if document.progress < 0 and document.run == 0:
                processing.resume_index(db, document, batch)
                db.execute(
                    update(Chunk)
                    .where(
                        Chunk.document_id == document_id,
                        or_(Chunk.batch_id == batch, Chunk.deleted),
                        Chunk.index_status == "failed",
                    )
                    .values(index_status="pending", index_error=None, index_attempts=0,
                            next_index_at=None, updated_at=utcnow_naive())
                )
                document.run = 1
                document.progress = 0.8
                document.progress_msg = progress_line("正在重新建立分块索引")
                complete_batch(db, document)
            return None
        # 排队时 active_batch_id 已暂停旧交接。等 Worker 接管后再清理，
        # 这样确认未发布并撤销登记时，原批次仍可继续交接。
        document.pending_handoffs = []
        document.chunks_handoff_retry_at = None
        db.flush()
        # 同一批次内登记 Wiki 来源，文档进度只由源任务维护。
        wiki = _source_start(db, document_id, batch.split(":", 1)[1], replace=True)
        if document.run != 1:
            document.process_begin_at = utcnow_naive()
            document.run = 1
            document.progress_msg = message
        attempt = processing.pickup(
            db, document, batch,
            wiki_version=wiki["requested_version"] if wiki and wiki.get("wiki_enabled") else None,
        )
        return BatchStart(wiki=wiki is not None, attempt=attempt)


def _check_batch(document: Document | None, batch: str) -> Document:
    if (
        document is None
        or document.active_batch_id != batch
        or document.run != 1
        or document.chunks_delete_requested_at is not None
        or document.active_batch_sealed_at is not None
    ):
        raise BatchSuperseded
    return document


def _stable_chunks(
    document_id: uuid.UUID, batch: str, chunks: list[DocumentChunk]
) -> list[ChunkData]:
    ids = {
        chunk.metadata["doc_id"]: uuid.uuid5(
            document_id, f"{batch}:{position}:{chunk.metadata.get('chunk_type')}"
        ).hex
        for position, chunk in enumerate(chunks)
    }
    if len(ids) != len(chunks):
        raise InvalidChunk("chunk_id")
    result = []
    for chunk in chunks:
        metadata = dict(chunk.metadata)
        metadata["doc_id"] = ids[metadata["doc_id"]]
        for field in ("parent_id", "source_chunk_id"):
            if ref := metadata.get(field):
                if ref not in ids:
                    raise InvalidChunk(field)
                metadata[field] = ids[ref]
        result.append(
            ChunkData.from_document_chunk(chunk.model_copy(update={"metadata": metadata}))
        )
    return result


def persist_batch(
    runtime: ProcessRuntime,
    document_id: uuid.UUID,
    batch: str,
    chunks: list[DocumentChunk],
    *,
    message: str,
    handoffs: list[str],
    media_enabled: bool = False,
) -> None:
    records = _stable_chunks(document_id, batch, chunks)
    edits = edit_batch_id(batch)
    # 关系目标先落库，因此前几个事务里的引用也始终有效。
    records.sort(key=lambda row: (not row.reference_only, row.sort_id, row.chunk_id))
    # 首批写入前检查整批角色，避免非法末项造成合法前缀已经落库。
    kinds = {row.chunk_type for row in records}
    # 分块首次提交后索引器才可见。借用下一页或封口的原事务登记，不增加写事务。
    first_commit: datetime | None = None

    def resume_write(db: Session) -> Document:
        nonlocal first_commit
        current = _check_batch(document_for_update(db, document_id), batch)
        if first_commit is not None:
            processing.first_chunk(db, current, batch, first_commit)
            first_commit = None
        return current

    pages = batched(records, runtime.settings.kb_chunk_pg_write_batch_size)
    for page_number, page in enumerate(pages):
        with runtime.database.sync_session() as db, db.begin():
            document = resume_write(db)
            for kind in kinds:
                require_chunk_type(document, kind)
            base = 0
            if document.active_batch_mode == "append":
                base = (
                    db.scalar(
                        select(func.max(Chunk.sort_id)).where(
                            Chunk.document_id == document_id,
                            Chunk.batch_id.is_distinct_from(batch),
                            Chunk.deleted.is_(False),
                        )
                    )
                    or 0
                )
            known = {
                row.chunk_id: row
                for row in db.scalars(
                    chunk_rows(document_id).where(
                        Chunk.chunk_id.in_([data.chunk_id for data in page])
                    )
                )
            }
            for data in page:
                value = replace(
                    data,
                    sort_id=data.sort_id + base,
                    status=int(document.status == 1 and data.is_enabled),
                )
                if row := known.get(data.chunk_id):
                    if row.batch_id == edits:
                        continue  # 接口修改或删除后，同一任务重投不得覆盖。
                    if document.active_batch_mode == "append":
                        # 两次写入之间用户可能新增或删除了 QA，已分配的位置不变。
                        value = replace(value, sort_id=row.sort_id)
                    if row.deleted or row.batch_id != batch or ChunkData.from_row(row) != value:
                        raise InvalidChunk("batch_replay")
                else:
                    try:
                        check_relations(db, document, value)
                    except InvalidChunk:
                        # 父块先于子块落库，用户可能已在两页之间删除了它。
                        ref = value.parent_id or value.source_chunk_id
                        parent = db.get(Chunk, (document.id, ref)) if ref else None
                        if parent is None or not parent.deleted or parent.batch_id != edits:
                            raise
                        retire(insert_chunk(db, document, value, batch=edits))
                        continue
                    insert_chunk(db, document, value, batch=batch)
                # 同一页内的子块/QA 可能引用刚写入的父块或来源块。
                if value.reference_only:
                    db.flush()
        if page_number == 0:
            first_commit = utcnow_naive()
    with runtime.database.sync_session() as db, db.begin():
        document = resume_write(db)
        # 仅本轮显式变更过的 ID 可以缺席；其他缺失或多出的解析块仍报错。
        expected = {data.chunk_id for data in records}
        for key, owner, deleted in db.execute(
            select(Chunk.chunk_id, Chunk.batch_id, Chunk.deleted).where(
                Chunk.document_id == document_id, Chunk.batch_id.in_((batch, edits))
            )
        ):
            if owner == batch and (deleted or key not in expected):
                raise InvalidChunk("batch_replay")
            expected.discard(key)
        if expected:
            raise InvalidChunk("batch_replay")
        if document.active_batch_mode == "replace":
            for row in db.scalars(
                chunk_rows(document_id)
                .where(
                    Chunk.batch_id.is_distinct_from(batch),
                    Chunk.batch_id.is_distinct_from(edits),
                    or_(Chunk.deleted.is_(False), Chunk.index_status == "failed"),
                )
                .order_by(Chunk.chunk_id)
                .with_for_update()
            ):
                retire(row)
                # 旧块已在本事务中撤下。取消或索引失败时也不能继续计数。
                settle_count(document, row)
        document.chunks_initialized = True
        document.active_batch_sealed_at = utcnow_naive()
        document.active_batch_handoffs = handoffs
        document.progress = 0.8
        document.progress_msg = message
        db.flush()
        index_work = bool(records) or db.scalar(
            select(Chunk.chunk_id).where(
                Chunk.document_id == document_id, Chunk.deleted, outstanding()
            ).limit(1)
        ) is not None
        processing.seal(db, document, batch, media_enabled=media_enabled, index_work=index_work)
        complete_batch(db, document)


def fail_batch(
    runtime: ProcessRuntime, document_id: uuid.UUID, batch: str, message: str,
    *, code: str = "KB_DOC_PROCESSING_FAILED",
) -> None:
    with runtime.database.sync_session() as db, db.begin():
        document = document_for_update(db, document_id)
        if (
            document is not None
            and document.active_batch_id == batch
            and document.run != 2
            and document.active_batch_sealed_at is None
            and document.chunks_delete_requested_at is None
        ):
            document.run = 0
            document.progress = -1.0
            document.progress_msg = message.replace("\x00", "")
            processing.fail(db, document, batch, code)


def cancel_batch(db: Session, document: Document) -> None:
    if document.active_batch_id:
        _retire_batch_rows(db, document, document.active_batch_id)
        processing.cancel(db, document)
        document.active_batch_id = None
        document.active_batch_mode = None
        document.active_batch_sealed_at = None
        document.active_batch_handoffs = []
    document.pending_handoffs = []


def note_index_retry(document: Document, row: Chunk) -> None:
    """仅在已通过批次与租约校验的回执事务中记录已安排的重试。"""
    if (
        row.index_status == "pending" and row.next_index_at is not None
        and document.run == 1 and document.active_batch_id
        and document.active_batch_sealed_at is not None
        and (row.batch_id == document.active_batch_id or row.deleted)
    ):
        document.progress_msg = update_retry(document.progress_msg, "建立索引", retry=True)


def _index_failure(error: str | None, *, qa: bool = False) -> tuple[str, str]:
    # 兼容旧回执，绝不直接把 index_error 中的 ES 诊断写入文档进度。
    fallback = ("KB_INDEX_WRITE_FAILED", failure("问答入库" if qa else "文档入库"))
    if not error or not error.startswith("{"):
        return fallback
    try:
        payload = json.loads(error)
    except ValueError:
        return fallback
    if not isinstance(payload, dict):
        return fallback
    if payload.get("code") == "KB_CHUNK_MODEL_INPUT_RANGE":
        hint = (
            "问答长度不符合模型要求，请检查问题和答案的长度后重新导入"
            if qa else "分块长度不符合向量模型要求，请调整分块长度后重试"
        )
        return "KB_CHUNK_MODEL_INPUT_RANGE", hint
    message = payload.get("model_message")
    if isinstance(message, str) and message.strip():
        return "KB_INDEX_WRITE_FAILED", failure(
            "问答向量化" if qa else "分块向量化", model_advice(message)
        )
    return fallback


def complete_batch(db: Session, document: Document) -> None:
    batch = document.active_batch_id
    if (
        batch is None
        or document.active_batch_sealed_at is None
        or document.run != 1
        or document.chunks_delete_requested_at is not None
    ):
        return
    pending = (
        Chunk.document_id == document.id,
        or_(Chunk.batch_id == batch, Chunk.deleted),
        outstanding(),
    )
    failed = db.execute(
        select(Chunk.index_error).where(*pending, Chunk.index_status == "failed").limit(1)
    ).first()
    if failed is not None:
        code, hint = _index_failure(failed.index_error, qa=batch.startswith("qa:"))
        processing.fail(db, document, batch, code)
        document.run = 0
        document.progress = -1.0
        document.progress_msg = add_progress(
            update_retry(document.progress_msg, "建立索引", retry=False),
            hint,
        )
        return
    if db.scalar(select(Chunk.chunk_id).where(*pending).limit(1)):
        return
    target_rows = (
        Chunk.document_id == document.id,
        Chunk.deleted.is_(False),
        Chunk.chunk_type.is_distinct_from("parent"),
        or_(Chunk.chunk_type.is_distinct_from("qa"), Chunk.source_chunk_id.is_(None)),
    )
    if document.active_batch_mode == "replace":
        db.execute(
            update(Chunk)
            .where(
                Chunk.document_id == document.id,
                Chunk.counted_in_document,
                Chunk.deleted,
            )
            .values(counted_in_document=False)
        )
        # 已独立收到回执的接口写入参与本次汇总；尚在排队的由后续回执结算。
        target_rows += (or_(Chunk.batch_id == batch, Chunk.counted_in_document),)
        document.chunk_num = db.scalar(select(func.count()).select_from(Chunk).where(*target_rows))
    else:
        target_rows += (Chunk.batch_id == batch,)
        extra = db.scalar(
            select(func.count())
            .select_from(Chunk)
            .where(*target_rows, Chunk.counted_in_document.is_(False))
        )
        document.chunk_num = (document.chunk_num or 0) + extra
    db.execute(
        update(Chunk).where(*target_rows, Chunk.counted_in_document.is_(False))
        .values(counted_in_document=True)
    )
    document.pending_handoffs = document.active_batch_handoffs
    document.chunks_handoff_retry_at = None
    document.active_batch_handoffs = []
    document.last_completed_batch_id = batch
    document.active_batch_id = None
    document.active_batch_mode = None
    document.active_batch_sealed_at = None
    document.run = 0
    # 文档状态只表示源文档解析、分块和索引是否完成。Wiki 是完成分块后的
    # 异步交接，不能阻塞文档及其分块列表变为可见。
    document.progress = 1.0
    processing.complete(db, document, batch)
    if document.process_begin_at is not None:
        document.process_duration = (utcnow_naive() - document.process_begin_at).total_seconds()
    result = f"分块处理完成，共 {document.chunk_num} 个分块"
    is_qa = batch.startswith("qa:")
    if is_qa:
        result = f"共保存 {document.chunk_num} 组问答"
    if "wiki_incomplete" in document.pending_handoffs:
        result += "，部分问答未导入"
    elif "wiki" in document.pending_handoffs:
        result += "，Wiki 将单独整理"
    elif not is_qa and document.process_begin_at:
        seconds = int(document.process_duration)
        if seconds >= 0:
            result += f"，用时 {seconds} 秒" if seconds else "，用时不足 1 秒"
    document.progress_msg = add_progress(
        update_retry(document.progress_msg, "建立索引", retry=False), result
    )
