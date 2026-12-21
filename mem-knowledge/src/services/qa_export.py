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
) -> list[dict[str, str]]:
    kb = uuid.UUID(str(kb_id))
    if runtime.settings.kb_chunk_read_from_es:
        scope = es_chunks.scope(kb, *public_documents())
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
            *public_documents()).order_by(Chunk.document_id, Chunk.sort_id, Chunk.chunk_id)
    if document_id is None:
        query = query.where(Chunk.status == 1, Document.status == 1)
    else:
        query = query.where(Chunk.document_id == uuid.UUID(str(document_id)))
    async with runtime.database.async_session() as db:
        return [{"question": question or "", "answer": answer or ""}
                for question, answer in (await db.execute(query)).all()]


def _write_csv_file(pairs: list[dict[str, str]], *, require_rows: bool) -> str | None:
    if require_rows and not pairs:
        return None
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


def _write_xlsx_file(pairs: list[dict[str, str]]) -> str | None:
    if not pairs:
        return None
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
    path = await asyncio.to_thread(_write_csv_file, pairs, require_rows=False)
    assert path is not None
    return path


async def write_document_export(
    runtime: ProcessRuntime,
    kb_id: uuid.UUID | str,
    document_id: uuid.UUID | str,
    file_ext: str | None,
) -> tuple[str, str] | None:
    pairs = await collect_qa_pairs(runtime, kb_id, document_id)
    if (file_ext or "").lower() in {".xlsx", ".xls"}:
        path = await asyncio.to_thread(_write_xlsx_file, pairs)
        return (path, QA_XLSX_MEDIA_TYPE) if path else None
    path = await asyncio.to_thread(_write_csv_file, pairs, require_rows=True)
    return (path, QA_CSV_MEDIA_TYPE) if path else None


async def iter_export_file(path: str, chunk_size: int = 1024 * 1024) -> AsyncIterator[bytes]:
    async with aiofiles.open(path, "rb") as file:
        while chunk := await file.read(chunk_size):
            yield chunk


def cleanup_export_file(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
