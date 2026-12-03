"""Synchronous QA import processing for the dedicated Celery worker."""

from __future__ import annotations

import csv
import io
import logging
import time
import uuid
from dataclasses import dataclass
from typing import cast

from redbear_model import QWEN3_VL_EMBEDDING_DIMENSION

from ..application.runtime import ProcessRuntime
from ..integrations.model.embedding import RedBearEmbeddings
from ..integrations.model.invoke_backend import ref_from_view
from ..integrations.model.views import is_qwen3_vl_embedding_view
from ..models.owned import Document, Knowledge
from ..models.references import Workspace
from ..rag.models.chunk import DocumentChunk
from ..rag.models.retrieval_unit import RetrievalUnitKind
from ..rag.models.task_runtime import TaskModelFactory
from ..rag.vdb.field import Field
from ..rag.vdb.vector_store import TaskVectorStore
from ..repositories.parser_configuration import ParserConfigurationRepository
from ..tasks.observability import BusinessOutcome, TaskRun
from ..utils.datetime_utils import to_iso_z, to_timestamp_ms, utcnow, utcnow_naive
from . import chunk_storage
from .document_mutation_guard import DocumentMutationLeaseLost, sync_document_mutation_guard
from .document_task_lifecycle import (
    DocumentTaskAborted,
    cleanup_interrupted_task_vectors,
    ensure_document_active,
)
from .knowledge_file_storage import KnowledgeFileStorage

logger = logging.getLogger(__name__)
QA_UNSUPPORTED_FORMAT_ERROR = (
    "Only CSV (.csv) or Excel (.xlsx/.xls) files are supported"
)


class _SafeQAImportError(RuntimeError):
    """An error whose stable message may cross the task result boundary."""


@dataclass(frozen=True)
class _QAImportSnapshot:
    file_id: str
    file_name: str
    file_created_at: int | None
    embedding_id: uuid.UUID | None
    tenant_id: uuid.UUID
    rag_enabled: bool


def _progress_ts() -> str:
    value = to_iso_z(utcnow())
    assert value is not None
    return value


def _progress_message(lines: list[str]) -> str:
    return "\n".join(lines) + "\n"


def _mark_running(
    runtime: ProcessRuntime,
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    progress_lines: list[str],
) -> _QAImportSnapshot | dict[str, object]:
    with runtime.database.sync_session() as session:
        document = session.get(Document, document_id)
        knowledge = session.get(Knowledge, kb_id)
        if document is None or knowledge is None or document.kb_id != kb_id:
            logger.error(
                "QA import document or knowledge not found: document=%s knowledge=%s",
                document_id,
                kb_id,
            )
            return {"error": "document or knowledge not found", "imported": 0}
        workspace = session.get(Workspace, knowledge.workspace_id)
        if workspace is None:
            raise _SafeQAImportError("knowledge workspace not found")
        configuration = ParserConfigurationRepository(session).get_effective_knowledge(kb_id)
        if configuration is None:
            raise _SafeQAImportError("knowledge configuration not found")
        rag_enabled = configuration.index_strategy in {"rag", "rag_wiki"}
        if rag_enabled and knowledge.embedding_id is None:
            raise _SafeQAImportError(f"embedding_id config error: {knowledge.id}")

        snapshot = _QAImportSnapshot(
            file_id=str(document.file_id),
            file_name=document.file_name,
            file_created_at=to_timestamp_ms(document.created_at),
            embedding_id=cast(uuid.UUID | None, knowledge.embedding_id),
            tenant_id=workspace.tenant_id,
            rag_enabled=rag_enabled,
        )
        progress_lines.append(f"{_progress_ts()} Start to import QA.")
        from .wiki.source import apply_source_update

        def update(document):
            document.progress = 0.0
            document.progress_msg = _progress_message(progress_lines)
            document.process_begin_at = utcnow_naive()
            document.process_duration = 0.0
            document.run = 1

        apply_source_update(session, document, update)
        session.commit()
        return snapshot


def _load_contents(
    runtime: ProcessRuntime,
    contents: bytes | None,
    file_key: str | None,
) -> bytes:
    if contents is not None:
        return contents
    if not file_key:
        raise _SafeQAImportError("contents or file_key is required for QA import")
    storage = KnowledgeFileStorage(runtime.storage)
    try:
        downloaded = runtime.run_async(lambda: storage.download(file_key))
    except Exception:
        raise _SafeQAImportError("QA storage download failed") from None
    if not downloaded:
        raise _SafeQAImportError("Downloaded empty QA file from storage")
    return downloaded


def _parse_csv(
    contents: bytes, *, reject_nul: bool = False,
) -> tuple[list[dict[str, str]], list[int]]:
    try:
        text = contents.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = contents.decode("gbk", errors="ignore")
    reader = csv.reader(io.StringIO(text), delimiter=",")

    pairs = []
    failed_rows = []
    for index, row in enumerate(reader):
        if index == 0:
            continue
        if len(row) >= 2 and row[0].strip():
            if reject_nul and ("\x00" in row[0] or "\x00" in row[1]):
                failed_rows.append(index + 1)
                continue
            pairs.append(
                {
                    "question": row[0].strip(),
                    "answer": row[1].strip() if row[1].strip() else "",
                }
            )
        elif len(row) >= 1 and row[0].strip():
            failed_rows.append(index + 1)
    return pairs, failed_rows


def _parse_excel(
    contents: bytes, *, reject_nul: bool = False,
) -> tuple[list[dict[str, str]], list[int]]:
    import openpyxl

    pairs = []
    failed_rows = []
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(contents), read_only=True)
        try:
            for sheet in workbook.worksheets:
                for index, row in enumerate(sheet.iter_rows(values_only=True)):
                    if index == 0:
                        continue
                    if len(row) >= 2 and row[0]:
                        question = str(row[0]).strip()
                        answer = str(row[1]).strip() if row[1] else ""
                        if reject_nul and ("\x00" in question or "\x00" in answer):
                            failed_rows.append(index + 1)
                        elif question:
                            pairs.append({"question": question, "answer": answer})
                    elif len(row) >= 1 and row[0]:
                        failed_rows.append(index + 1)
        finally:
            workbook.close()
    except Exception:
        raise _SafeQAImportError("Excel parse failed") from None
    return pairs, failed_rows


def _parse_qa_file(
    filename: str,
    contents: bytes,
    *,
    reject_nul: bool = False,
) -> tuple[list[dict[str, str]], list[int]]:
    if filename.endswith(".csv"):
        return _parse_csv(contents, reject_nul=reject_nul)
    if filename.endswith(".xlsx") or filename.endswith(".xls"):
        return _parse_excel(contents, reject_nul=reject_nul)
    raise _SafeQAImportError(QA_UNSUPPORTED_FORMAT_ERROR)


def _build_chunks(
    pairs: list[dict[str, str]],
    snapshot: _QAImportSnapshot,
    *,
    kb_id: str,
    document_id: str,
    sort_id: int,
) -> list[DocumentChunk]:
    chunks = []
    for pair in pairs:
        sort_id += 1
        metadata = {
            "doc_id": uuid.uuid4().hex,
            "file_id": snapshot.file_id,
            "file_name": snapshot.file_name,
            "file_created_at": snapshot.file_created_at,
            "document_id": document_id,
            "knowledge_id": kb_id,
            "sort_id": sort_id,
            "status": 1,
            "chunk_type": "qa",
            "question": pair["question"],
            "answer": pair["answer"],
        }
        chunks.append(DocumentChunk(page_content=pair["question"], metadata=metadata))
    return chunks


def _mark_complete(
    runtime: ProcessRuntime,
    document_id: uuid.UUID,
    chunk_count: int,
    clear_parse_task: bool,
    start_time: float,
    progress_lines: list[str],
) -> dict[str, object] | None:
    with runtime.database.sync_session() as session:
        document = session.get(Document, document_id)
        if document is None:
            logger.warning(
                "QA import document not found while completing: document=%s",
                document_id,
            )
            return {"error": "document not found", "imported": 0}
        progress_lines.append(f"{_progress_ts()} QA import done: {chunk_count} chunks.")
        from .wiki.source import apply_source_update

        def update(document):
            if not chunk_storage.writes_enabled(runtime):
                if clear_parse_task:
                    document.chunk_num = 0
                document.chunk_num += chunk_count
            document.progress = 1.0
            document.process_duration = time.time() - start_time
            document.run = 0
            document.progress_msg = _progress_message(progress_lines)

        apply_source_update(session, document, update)
        session.commit()
    return None


def _mark_failed(
    runtime: ProcessRuntime,
    document_id: uuid.UUID,
    safe_error: _SafeQAImportError,
    start_time: float,
    progress_lines: list[str],
) -> None:
    try:
        with runtime.database.sync_session() as session:
            document = session.get(Document, document_id)
            if document is None:
                return
            progress_lines.append(
                f"{_progress_ts()} QA import failed: {str(safe_error)[:200]}"
            )
            from .wiki.source import apply_source_update

            def update(document):
                document.progress = -1.0
                document.progress_msg = _progress_message(progress_lines)
                document.process_duration = time.time() - start_time
                document.run = 0

            apply_source_update(session, document, update)
            session.commit()
    except Exception as state_exc:
        logger.warning(
            "Failed to persist QA import failure state: document=%s error_type=%s",
            document_id,
            type(state_exc).__name__,
        )


def process_qa_import(
    runtime: ProcessRuntime,
    kb_id: str | uuid.UUID,
    document_id: str | uuid.UUID,
    filename: str,
    contents: bytes | None = None,
    file_key: str | None = None,
    clear_parse_task: bool = False,
    *,
    run: TaskRun,
) -> dict[str, object]:
    """Import QA rows while preserving the legacy task result and document state."""

    start_time = time.time()
    progress_lines = [f"{_progress_ts()} QA import task has been received."]
    normalized_document_id: uuid.UUID | None = None
    chunks: list[DocumentChunk] = []
    write_started = False
    completion_persisted = False
    managed = chunk_storage.writes_enabled(runtime)
    saved_ids: list[str] = []
    error_code = "KB_QA_PROCESSING_FAILED"
    try:
        try:
            normalized_document_id = uuid.UUID(str(document_id))
            normalized_kb_id = uuid.UUID(str(kb_id))
        except ValueError:
            raise _SafeQAImportError("badly formed hexadecimal UUID string") from None
        from .wiki.source import begin_source, finish_source

        wiki_source = begin_source(runtime, normalized_document_id, run.context.task_id)
        if wiki_source and wiki_source["source_ready"]:
            finish_source(runtime, normalized_document_id, run.context.task_id)
            run.finish(BusinessOutcome.SUCCESS)
            return {"wiki_handoff_recovered": True}
        with run.stage("load_document"):
            snapshot = _mark_running(
                runtime,
                normalized_kb_id,
                normalized_document_id,
                progress_lines,
            )
        if isinstance(snapshot, dict):
            run.finish(
                BusinessOutcome.FAILURE,
                error_code="KB_QA_DOCUMENT_NOT_FOUND",
            )
            return snapshot
        ensure_document_active(runtime, normalized_document_id)

        with run.stage("load_contents"):
            loaded_contents = _load_contents(runtime, contents, file_key)
        error_code = "KB_QA_FILE_PARSE_FAILED"
        try:
            with run.stage("parse_file"):
                pairs, failed_rows = _parse_qa_file(
                    filename, loaded_contents, reject_nul=chunk_storage.writes_enabled(runtime),
                )
        except _SafeQAImportError:
            raise
        except Exception:
            raise _SafeQAImportError("QA file parsing failed") from None
        if not pairs:
            logger.warning("No valid QA pairs found: document=%s", normalized_document_id)
            raise _SafeQAImportError("No valid QA pairs found")
        ensure_document_active(runtime, normalized_document_id)
        progress_lines.append(f"{_progress_ts()} Parsed {len(pairs)} QA pairs.")
        run.progress(
            stage="parse_file",
            fraction=0.3,
            detail="qa_pairs_parsed",
            display_message=progress_lines[-1],
            counts={"chunks": len(pairs), "failed": len(failed_rows)},
            force=True,
        )

        if managed:
            error_code = "KB_QA_VECTOR_WRITE_FAILED"
            chunks = _build_chunks(
                pairs, snapshot, kb_id=str(normalized_kb_id),
                document_id=str(normalized_document_id),
                sort_id=0,
            )
            with run.stage("write_chunks"):
                write_started = True
                saved_ids = chunk_storage.write_task_batch(
                    runtime, normalized_kb_id, normalized_document_id, run.context.task_id,
                    chunks, replace=clear_parse_task, count=len(chunks),
                )
        else:
            error_code = "KB_QA_MODEL_INIT_FAILED"
            embeddings = None
            multimodal = False
            try:
                if snapshot.rag_enabled:
                    with run.stage("resolve_embedding"):
                        assert snapshot.embedding_id is not None
                        embedding_config = TaskModelFactory(runtime).resolve_embedding(
                            snapshot.embedding_id,
                            snapshot.tenant_id,
                        )
                        multimodal = is_qwen3_vl_embedding_view(embedding_config)
                        embeddings = RedBearEmbeddings.for_invoke_ref(
                            ref_from_view(embedding_config, snapshot.tenant_id),
                            pool=runtime.model_runtime,
                            multimodal=multimodal,
                        )
            except Exception:
                raise _SafeQAImportError("QA model initialization failed") from None

            error_code = "KB_QA_VECTOR_WRITE_FAILED"
            try:
                with run.stage("prepare_batches"):
                    vector_store = TaskVectorStore(
                        runtime.elasticsearch.sync_client(),
                        normalized_kb_id,
                        embeddings,
                        vectorize=snapshot.rag_enabled,
                        structured_multimodal=multimodal,
                        embedding_dimension=QWEN3_VL_EMBEDDING_DIMENSION if multimodal else None,
                    )
                sort_id = 0
                if not clear_parse_task:
                    with run.stage("read_existing_sort"):
                        _, items = vector_store.search_by_segment(
                            document_id=str(normalized_document_id),
                            pagesize=1,
                            page=1,
                            asc=False,
                        )
                    if items:
                        sort_id = items[0].metadata["sort_id"]

                chunks = _build_chunks(
                    pairs,
                    snapshot,
                    kb_id=str(normalized_kb_id),
                    document_id=str(normalized_document_id),
                    sort_id=sort_id,
                )
                batch_size = min(runtime.settings.embedding_batch_size or 10, 20)
                prepared_batches = []
                for start in range(0, len(chunks), batch_size):
                    ensure_document_active(runtime, normalized_document_id)
                    prepared_batches.append(
                        vector_store.prepare_chunks(chunks[start : start + batch_size])
                    )
                prepared_count = (
                    sum(
                        action["_source"].get(Field.UNIT_KIND.value)
                        == RetrievalUnitKind.CHUNK_RECORD.value
                        for batch in prepared_batches
                        for action in batch.actions
                    )
                    if multimodal
                    else sum(batch.chunk_count for batch in prepared_batches)
                )
                if prepared_count != len(chunks):
                    raise RuntimeError("Prepared chunk count does not match input count")
                if clear_parse_task:
                    with run.stage("delete_old_chunks"):
                        with sync_document_mutation_guard(
                            runtime.redis.sync_client(), normalized_document_id
                        ) as guard:
                            ensure_document_active(runtime, normalized_document_id)
                            guard.ensure_owned()
                            vector_store.delete_by_metadata_field(
                                "document_id",
                                str(normalized_document_id),
                            )
                            guard.ensure_owned()
                with run.stage("write_elasticsearch"):
                    with sync_document_mutation_guard(
                        runtime.redis.sync_client(), normalized_document_id
                    ) as guard:
                        ensure_document_active(runtime, normalized_document_id)
                        guard.ensure_owned()
                        write_started = True
                        vector_store.write_prepared_batches(prepared_batches)
                        guard.ensure_owned()
            except (DocumentTaskAborted, DocumentMutationLeaseLost):
                raise
            except Exception:
                raise _SafeQAImportError("QA vector processing failed") from None

        error_code = "KB_TASK_STATE_PERSIST_FAILED"
        ensure_document_active(runtime, normalized_document_id)
        with run.stage("persist_document"):
            completion_error = _mark_complete(
                runtime,
                normalized_document_id,
                len(chunks),
                clear_parse_task,
                start_time,
                progress_lines,
            )
        if completion_error is not None:
            run.finish(
                BusinessOutcome.ABORTED,
                error_code="KB_QA_IMPORT_ABORTED",
            )
            return completion_error
        completion_persisted = True
        if not failed_rows:
            finish_source(
                runtime, normalized_document_id, run.context.task_id,
                expected_chunk_ids=(
                    saved_ids if managed else [str(chunk.metadata["doc_id"]) for chunk in chunks]
                ),
                replace_source=clear_parse_task,
            )
        elif wiki_source:
            from .wiki.source import incomplete_source

            incomplete_source(runtime, normalized_document_id, run.context.task_id)
        logger.info(
            "QA import completed: document=%s imported=%s failed=%s",
            normalized_document_id,
            len(chunks),
            len(failed_rows),
        )
        run.finish(
            BusinessOutcome.SUCCESS,
            counts={"chunks": len(chunks), "failed": len(failed_rows)},
        )
        return {"imported": len(chunks), "failed_rows": failed_rows}
    except Exception as exc:
        from ..rag.wiki.config import WikiSuperseded
        from .wiki.source import WikiHandoffPending

        if isinstance(exc, (WikiHandoffPending, WikiSuperseded)):
            raise
        aborted = isinstance(exc, DocumentTaskAborted)
        if (
            isinstance(exc, (DocumentMutationLeaseLost, DocumentTaskAborted))
            and normalized_document_id is not None
            and write_started
        ):
            try:
                if managed and not completion_persisted:
                    chunk_storage.discard_task_chunks(
                        runtime, normalized_kb_id, normalized_document_id, run.context.task_id,
                        saved_ids or [str(chunk.metadata["doc_id"]) for chunk in chunks],
                        replace=clear_parse_task,
                    )
                elif not managed:
                    cleanup_interrupted_task_vectors(
                        runtime, normalized_kb_id, normalized_document_id,
                        [str(chunk.metadata["doc_id"]) for chunk in chunks],
                    )
            except Exception as cleanup_exc:
                logger.warning(
                    "Late QA vector cleanup failed: document=%s error_type=%s",
                    normalized_document_id,
                    type(cleanup_exc).__name__,
                )
                if aborted:
                    aborted = False
                    exc = _SafeQAImportError("QA cancellation cleanup failed")
                    error_code = "KB_QA_VECTOR_WRITE_FAILED"
        if aborted:
            logger.info("QA import aborted: document=%s", normalized_document_id or document_id)
            run.finish(
                BusinessOutcome.ABORTED,
                error_code="KB_QA_IMPORT_ABORTED",
                detail="document_deleted_or_cancelled",
            )
            return {"error": "document deleted or cancelled", "imported": 0}
        safe_error = (
            exc
            if isinstance(exc, _SafeQAImportError)
            else _SafeQAImportError("QA import failed")
        )
        logger.error(
            "QA import failed: document=%s error_type=%s",
            normalized_document_id or document_id,
            type(exc).__name__,
        )
        if normalized_document_id is not None:
            _mark_failed(
                runtime,
                normalized_document_id,
                safe_error,
                start_time,
                progress_lines,
            )
        run.finish(
            BusinessOutcome.FAILURE,
            error_code=error_code,
            exc=exc,
        )
        return {"error": str(safe_error), "imported": 0}
    finally:
        if clear_parse_task:
            try:
                from ..tasks.state import release_parse_task

                release_parse_task(runtime.redis.sync_client(),
                                   normalized_document_id or document_id, run.context.task_id)
            except Exception as cleanup_exc:
                logger.warning(
                    "Failed to clear QA parse state: document=%s error_type=%s",
                    normalized_document_id,
                    type(cleanup_exc).__name__,
                )


__all__ = ["process_qa_import"]
