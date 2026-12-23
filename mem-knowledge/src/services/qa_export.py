"""QA export behavior adapted from the legacy interface-side service."""

from __future__ import annotations

import asyncio
import csv
import os
import tempfile
import uuid
from collections.abc import AsyncIterator

import aiofiles
from sqlalchemy import select

from ..application.runtime import ProcessRuntime
from ..models.owned import Chunk, Document
from ..repositories import es_chunks
from ..repositories.chunks import public_documents

QA_EXPORT_COLUMNS = ("question", "answer")
QA_CSV_MEDIA_TYPE = "text/csv"
QA_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def collection_name_for_knowledge(knowledge_id: uuid.UUID | str) -> str:
    return f"Vector_index_{knowledge_id}_Node".lower()


def make_qa_export_filename(knowledge_name: str | None) -> str:
    safe_name = (knowledge_name or "").strip().replace("/", "_").replace("\\", "_")
    return f"{safe_name}_qa_export.csv" if safe_name else "qa_export.csv"


async def collect_qa_pairs(
    runtime: ProcessRuntime, kb_id: uuid.UUID | str, document_id: uuid.UUID | str | None = None,
    *, require_complete_doc: bool = False,
) -> list[dict[str, str]]:
    kb = uuid.UUID(str(kb_id))
    # 管理端按当前读源中可见的问答导出，不等待整篇处理完成。删除中的文档始终排除。
    visibility = public_documents() if require_complete_doc else (
        Document.chunks_delete_requested_at.is_(None),
    )
    if runtime.settings.kb_chunk_read_from_es:
        scope = es_chunks.scope(kb, *visibility)
        if document_id is not None:
            scope = scope.where(Document.id == uuid.UUID(str(document_id)))
        else:
            scope = scope.where(Document.status == 1)
        pairs = [
            (doc.id, data.sort_id, data.chunk_id, data.question, data.answer)
            async for doc, data, _, _ in es_chunks.scan(runtime, kb, scope, qa_only=True)
            if data.chunk_type == "qa" and (document_id is not None or data.status == 1)
        ]
        return [{"question": q or "", "answer": a or ""} for _, _, _, q, a in sorted(pairs)]
    query = select(Chunk.question, Chunk.answer).join(
        Document, (Document.id == Chunk.document_id) & (Document.kb_id == Chunk.knowledge_id)
    ).where(Chunk.knowledge_id == kb, Chunk.chunk_type == "qa", Chunk.deleted.is_(False),
            *visibility).order_by(Chunk.document_id, Chunk.sort_id, Chunk.chunk_id)
    if document_id is None:
        query = query.where(Chunk.status == 1, Document.status == 1)
    else:
        query = query.where(Chunk.document_id == uuid.UUID(str(document_id)))
    async with runtime.database.async_session() as db:
        return [{"question": question or "", "answer": answer or ""}
                for question, answer in (await db.execute(query)).all()]


def _write_csv_file(pairs: list[dict[str, str]]) -> str:
    descriptor, path = tempfile.mkstemp(prefix="memorybear-qa-export-", suffix=".csv")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8-sig", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(QA_EXPORT_COLUMNS)
            for pair in pairs:
                writer.writerow([pair["question"], pair["answer"]])
    except Exception:
        cleanup_export_file(path)
        raise
    return path


def _write_xlsx_file(pairs: list[dict[str, str]]) -> str:
    import openpyxl

    descriptor, path = tempfile.mkstemp(prefix="memorybear-qa-export-", suffix=".xlsx")
    os.close(descriptor)
    workbook = openpyxl.Workbook(write_only=True)
    try:
        sheet = workbook.create_sheet()
        sheet.append(QA_EXPORT_COLUMNS)
        for pair in pairs:
            sheet.append([pair["question"], pair["answer"]])
        workbook.save(path)
        return path
    except Exception:
        cleanup_export_file(path)
        raise
    finally:
        workbook.close()


async def write_knowledge_csv(runtime: ProcessRuntime, kb_id: uuid.UUID | str) -> str:
    pairs = await collect_qa_pairs(runtime, kb_id)
    return await asyncio.to_thread(_write_csv_file, pairs)


async def write_document_export(
    runtime: ProcessRuntime,
    kb_id: uuid.UUID | str,
    document_id: uuid.UUID | str,
    file_ext: str | None,
    *,
    export_available: bool = False,
) -> tuple[str, str] | None:
    pairs = await collect_qa_pairs(
        runtime, kb_id, document_id, require_complete_doc=not export_available,
    )
    # V1 单文件和 ZIP 沿用原有空结果处理；管理端单文件即使没有问答也保留表头。
    if not pairs and not export_available:
        return None
    if (file_ext or "").lower() in {".xlsx", ".xls"}:
        return await asyncio.to_thread(_write_xlsx_file, pairs), QA_XLSX_MEDIA_TYPE
    return await asyncio.to_thread(_write_csv_file, pairs), QA_CSV_MEDIA_TYPE


async def iter_export_file(path: str, chunk_size: int = 1024 * 1024) -> AsyncIterator[bytes]:
    async with aiofiles.open(path, "rb") as file:
        while chunk := await file.read(chunk_size):
            yield chunk


def cleanup_export_file(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
