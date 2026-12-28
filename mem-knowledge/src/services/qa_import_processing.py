"""Synchronous QA import processing for the dedicated Celery worker."""

from __future__ import annotations

import csv
import io
import logging
import uuid
from contextlib import ExitStack
from dataclasses import dataclass

from ..application.runtime import ProcessRuntime
from ..models.owned import Document
from ..processing.links import qa_preparation
from ..processing.recorder import recording
from ..processing.telemetry import note
from ..rag.models.chunk import DocumentChunk
from ..repositories.chunks import BatchSuperseded
from ..tasks.observability import BusinessOutcome, TaskRun
from ..utils.datetime_utils import to_timestamp_ms
from ..utils.progress import merge_progress, progress_line
from ..utils.progress_errors import failure
from .chunk_batches import batch_identity, fail_batch, persist_batch, start_batch
from .document_task_lifecycle import (
    DocumentTaskAborted,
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


_IMPORT_HINTS = {
    "document or knowledge not found": "找不到文档或知识库，请刷新后查看",
    "QA storage download failed": failure("读取问答文件"),
    "Downloaded empty QA file from storage": "问答文件为空，请检查文件后重新上传",
    "No valid QA pairs found": "未找到有效问答。请用首行作为表头，第一列填问题，第二列填答案",
    "Excel parse failed": "无法读取工作簿，请确认文件能正常打开，或另存为 XLSX 后上传",
    "QA file parsing failed": "无法解析问答文件，请检查表头和前两列的内容后重新上传",
    QA_UNSUPPORTED_FORMAT_ERROR: "请上传 CSV 或 Excel 格式的问答文件",
}


def _load_snapshot(
    runtime: ProcessRuntime, kb_id: uuid.UUID, document_id: uuid.UUID,
) -> _QAImportSnapshot:
    with runtime.database.sync_session() as session:
        document = session.get(Document, document_id)
        if document is None or document.kb_id != kb_id:
            raise _SafeQAImportError("document or knowledge not found")
        return _QAImportSnapshot(
            file_id=str(document.file_id),
            file_name=document.file_name,
            file_created_at=to_timestamp_ms(document.created_at),
        )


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


def _parse_csv(contents: bytes) -> tuple[list[dict[str, str]], list[int]]:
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
        if any("\x00" in cell for cell in row[:2]):
            failed_rows.append(index + 1)
        elif len(row) >= 2 and row[0].strip():
            pairs.append(
                {
                    "question": row[0].strip(),
                    "answer": row[1].strip() if row[1].strip() else "",
                }
            )
        elif len(row) >= 1 and row[0].strip():
            failed_rows.append(index + 1)
    return pairs, failed_rows


def _excel_cell_text(value: object) -> str:
    if value is None:
        return ""
    # xlrd 将整数单元格读成浮点数，保留零值并与 XLSX 的整数表示一致。
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _parse_excel(contents: bytes) -> tuple[list[dict[str, str]], list[int]]:
    from ..rag.chunk.spreadsheet import iter_excel_sheets

    pairs = []
    failed_rows = []
    try:
        for _, rows in iter_excel_sheets(contents, data_only=False):
            next(rows, None)  # 每个工作表单独跳过表头。
            for row_number, row in enumerate(rows, start=2):
                question = _excel_cell_text(row[0]) if row else ""
                if not question:
                    continue
                if len(row) < 2:
                    failed_rows.append(row_number)
                    continue
                pairs.append({"question": question, "answer": _excel_cell_text(row[1])})
    except Exception:
        raise _SafeQAImportError("Excel parse failed") from None
    return pairs, failed_rows


def _parse_qa_file(
    filename: str,
    contents: bytes,
) -> tuple[list[dict[str, str]], list[int]]:
    if filename.lower().endswith(".csv"):
        return _parse_csv(contents)
    if filename.lower().endswith((".xlsx", ".xls")):
        return _parse_excel(contents)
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

    progress_lines = [progress_line("开始导入问答")]
    normalized_document_id: uuid.UUID | None = None
    chunks: list[DocumentChunk] = []
    batch = batch_identity("qa", run.context.task_id)
    tracking = ExitStack()
    error_code = "KB_QA_PROCESSING_FAILED"
    try:
        try:
            normalized_document_id = uuid.UUID(str(document_id))
            normalized_kb_id = uuid.UUID(str(kb_id))
        except ValueError:
            raise _SafeQAImportError("badly formed hexadecimal UUID string") from None
        with run.stage("load_document"), qa_preparation(runtime, normalized_document_id, batch):
            note(inputs={"文件类型": filename})
            snapshot = _load_snapshot(runtime, normalized_kb_id, normalized_document_id)
            started = start_batch(
                runtime, normalized_document_id, batch,
                "replace" if clear_parse_task else "append", merge_progress(None, progress_lines),
            )
            if started is None:
                note(result="skipped")
                run.finish(BusinessOutcome.SUCCESS)
                return {"source_already_committed": True}
        ensure_document_active(runtime, normalized_document_id)

        recorder = tracking.enter_context(recording(runtime, started.attempt))
        note(inputs={"文件类型": filename})
        with run.stage("load_contents"):
            note(inputs={"文件类型": filename})
            loaded_contents = _load_contents(runtime, contents, file_key)
            note(outputs={"实际字节数": len(loaded_contents)})
        error_code = "KB_QA_FILE_PARSE_FAILED"
        try:
            with run.stage("parse_file"):
                note(inputs={"实际字节数": len(loaded_contents), "文件类型": filename})
                pairs, failed_rows = _parse_qa_file(filename, loaded_contents)
                note(outputs={"有效行数": len(pairs), "无效行数": len(failed_rows)},
                     result="failure" if not pairs else "partial_failure" if failed_rows else None)
        except _SafeQAImportError:
            raise
        except Exception:
            raise _SafeQAImportError("QA file parsing failed") from None
        if not pairs:
            logger.warning("No valid QA pairs found: document=%s", normalized_document_id)
            raise _SafeQAImportError("No valid QA pairs found")
        ensure_document_active(runtime, normalized_document_id)
        recorder.parsed()
        summary = f"已识别 {len(pairs)} 组问答"
        if failed_rows:
            # 多工作表没有可靠的全局行号，只对 CSV 展示记录序号。
            if filename.lower().endswith(".csv"):
                rows = "、".join(map(str, failed_rows[:5]))
                location = f"第 {rows} 行" if len(failed_rows) <= 5 else f"第 {rows} 行等"
            else:
                location = "各工作表"
            summary = f"跳过 {len(failed_rows)} 行，请检查{location}的前两列。{summary}"
        progress_lines.append(progress_line(summary))
        run.progress(
            stage="parse_file",
            fraction=0.3,
            detail="qa_pairs_parsed",
            display_message=progress_lines[-1],
            counts={"chunks": len(pairs), "failed": len(failed_rows)},
            force=True,
        )

        error_code = "KB_TASK_STATE_PERSIST_FAILED"
        chunks = _build_chunks(pairs, snapshot, kb_id=str(normalized_kb_id),
                               document_id=str(normalized_document_id), sort_id=0)
        handoffs = []
        if started.wiki:
            handoffs.append("wiki_incomplete" if failed_rows else "wiki")
        ensure_document_active(runtime, normalized_document_id)
        with run.stage("persist_chunks"):
            note(inputs={"待写入数": len(chunks)})
            persist_batch(runtime, normalized_document_id, batch, chunks,
                          message=merge_progress(None, progress_lines), handoffs=handoffs)
            note(result="saved", outputs={"已保存数": len(chunks)})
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

        aborted = isinstance(exc, (DocumentTaskAborted, BatchSuperseded, WikiSuperseded))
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
            hint = _IMPORT_HINTS.get(str(safe_error), failure("问答导入"))
            progress_lines.append(progress_line(hint))
            fail_batch(runtime, normalized_document_id, batch, merge_progress(None, progress_lines),
                       code=error_code)
        run.finish(
            BusinessOutcome.FAILURE,
            error_code=error_code,
            exc=exc,
        )
        return {"error": str(safe_error), "imported": 0}
    finally:
        tracking.close()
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
