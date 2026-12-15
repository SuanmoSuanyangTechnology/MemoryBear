"""迁移冻结环境的历史分块。plan/verify 只读，apply 仅更新 PostgreSQL。"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import tempfile
import uuid
from collections.abc import Callable, Iterator
from dataclasses import asdict
from itertools import batched
from pathlib import Path

from sqlalchemy import select

from ..application.runtime import ProcessRuntime, get_worker_runtime
from ..models.owned import Document, Knowledge
from ..rag.models.chunk import DocumentChunk
from ..rag.models.retrieval_unit import build_retrieval_units
from ..rag.vdb.snapshot import iter_snapshot
from ..rag.vdb.vector_store import collection_name_for_knowledge
from ..repositories.chunks import (
    ChunkData,
    InvalidChunk,
    checked_text,
    chunk_rows,
    document_for_update,
    insert_chunk,
    integer_field,
)

logger = logging.getLogger(__name__)
INDEX_PATTERN = re.compile(r"vector_index_([0-9a-f-]{36})_node")
LOGICAL_KINDS = (None, "chunk_record")


def _identity(value: object, field: str) -> uuid.UUID:
    if not isinstance(value, str):
        raise InvalidChunk(field)
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise InvalidChunk(field) from exc


def _fixed_fields(source: dict, metadata: dict, key: str) -> ChunkData:
    body = source.get("page_content")
    if not isinstance(body, str):
        raise InvalidChunk("page_content")
    fields = dict(metadata, doc_id=key)
    # 历史召回按 status=1 查询。缺失 status 的旧行保持不可召回。
    fields.setdefault("status", 0)
    if len(fields.get("asset_file_ids") or []) > 10:
        raise InvalidChunk("asset_file_ids")
    for field in ("chunk_type", "parent_id", "source_chunk_id", "question", "answer"):
        if field in source:
            if field in metadata and source[field] != metadata[field]:
                raise InvalidChunk(field)
            fields[field] = source[field]
    data = ChunkData.from_document_chunk(DocumentChunk(page_content=body, metadata=fields))
    # 资产块的逻辑正文可能为空，记录仍须有可定位的图片。
    if body == "" and not data.asset_file_ids and data.block_type == "image":
        raise InvalidChunk("page_content")
    return data


def _payload(data: ChunkData) -> str:
    return json.dumps(asdict(data), ensure_ascii=True, sort_keys=True)


def _source_key(source: dict, metadata: dict) -> str:
    key = checked_text(source.get("chunk_id", metadata.get("doc_id")), "chunk_id", limit=256)
    if not key:
        raise InvalidChunk("chunk_id")
    if "chunk_id" in source and "doc_id" in metadata and metadata["doc_id"] != key:
        raise InvalidChunk("chunk_id")
    return key


def _prepare_spool(spool: sqlite3.Connection) -> None:
    spool.executescript("""
        CREATE TABLE logical (
            doc TEXT, chunk TEXT, payload TEXT, record INT, PRIMARY KEY(doc, chunk)
        );
        CREATE TABLE unit (doc TEXT, chunk TEXT, id TEXT, kind TEXT, position INT,
            asset TEXT, ref TEXT, body TEXT, PRIMARY KEY(doc, chunk, id));
        CREATE TABLE blocked (doc TEXT PRIMARY KEY);
    """)


def _read_index(
    runtime: ProcessRuntime, spool: sqlite3.Connection, kb: uuid.UUID, emit: Callable[[dict], None],
    index: str, confirm_empty: bool,
) -> bool | None:
    client = runtime.elasticsearch.sync_client()
    if not client.indices.exists(index=index):
        emit({"knowledge_id": str(kb), "index": index, "type": "index_absent",
              "confirmed_empty": confirm_empty})
        return True if confirm_empty else None

    valid = True
    for page in batched(iter_snapshot(client, index), 500):
        records = []
        for hit in page:
            source = hit.get("_source") or {}
            if source.get("projection_deleted") is True:
                continue
            metadata = source.get("metadata") or {}
            es_id = hit["_id"]
            try:
                if not isinstance(metadata, dict):
                    raise InvalidChunk("metadata")
                doc = _identity(metadata.get("document_id"), "document_id")
                record_kb = _identity(metadata.get("knowledge_id"), "knowledge_id")
            except InvalidChunk as exc:
                emit(
                    {"index": index, "es_id": es_id, "type": "invalid_identity", "field": exc.field}
                )
                valid = False
                continue
            records.append((doc, record_kb, es_id, source, metadata))

        with runtime.database.sync_session() as db:
            owners = dict(
                db.execute(
                    select(Document.id, Document.kb_id).where(
                        Document.id.in_({row[0] for row in records})
                    )
                ).all()
            )
        for doc, record_kb, es_id, source, metadata in records:
            key = str(doc)
            identity = {"index": index, "document_id": key, "es_id": es_id}
            if record_kb != kb or doc in owners and owners[doc] != kb:
                emit({**identity, "type": "knowledge_mismatch"})
                spool.execute("INSERT OR IGNORE INTO blocked VALUES (?)", (key,))
                valid = False
                continue
            if doc not in owners:
                emit({**identity, "type": "deleted_document_residual"})
                valid = False
                continue
            try:
                chunk_id = _source_key(source, metadata)
                kind = source.get("unit_kind")
                if kind in ("text", "image"):
                    position = integer_field(source.get("unit_index", 0), "unit_index")
                    spool.execute(
                        "INSERT INTO unit VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (key, chunk_id, es_id, kind, position,
                         checked_text(source.get("asset_file_id"), "asset_file_id"),
                         checked_text(source.get("return_chunk_id"), "return_chunk_id"),
                         checked_text(source.get("page_content"), "page_content")),
                    )
                    continue
                if kind not in LOGICAL_KINDS:
                    raise InvalidChunk("unit_kind")
                if kind == "chunk_record" and source.get("unit_index", 0) != 0:
                    raise InvalidChunk("unit_index")
                defaults = [f for f in ("sort_id", "status", "is_enabled") if f not in metadata]
                if defaults:
                    emit({**identity, "type": "default_fields", "fields": defaults})
                payload = _payload(_fixed_fields(source, metadata, chunk_id))
            except InvalidChunk as exc:
                emit({**identity, "type": "invalid_chunk", "field": exc.field})
                spool.execute("INSERT OR IGNORE INTO blocked VALUES (?)", (key,))
                valid = False
                continue
            old = spool.execute(
                "SELECT payload, record FROM logical WHERE doc=? AND chunk=?", (key, chunk_id)
            ).fetchone()
            if old is None:
                spool.execute(
                    "INSERT INTO logical VALUES (?, ?, ?, ?)",
                    (key, chunk_id, payload, int(kind == "chunk_record")),
                )
            else:
                duplicate = old == (payload, int(kind == "chunk_record"))
                if duplicate and kind == "chunk_record":
                    spool.execute(
                        "UPDATE logical SET record=1 WHERE doc=? AND chunk=?", (key, chunk_id)
                    )
                emit(
                    {
                        **identity,
                        "chunk_id": chunk_id,
                        "type": "duplicate" if duplicate else "conflicting_duplicate",
                    }
                )
                if not duplicate:
                    spool.execute("INSERT OR IGNORE INTO blocked VALUES (?)", (key,))
                    valid = False

    for doc, chunk_id, es_id in spool.execute("""
        SELECT u.doc, u.chunk, u.id FROM unit u LEFT JOIN logical l
        ON u.doc=l.doc AND u.chunk=l.chunk AND l.record=1 WHERE l.chunk IS NULL
    """):
        emit(
            {
                "index": index,
                "document_id": doc,
                "chunk_id": chunk_id,
                "es_id": es_id,
                "type": "unit_without_logical_chunk",
            }
        )
        spool.execute("INSERT OR IGNORE INTO blocked VALUES (?)", (doc,))
        valid = False
    for doc, chunk_id, payload in spool.execute(
        "SELECT doc, chunk, payload FROM logical WHERE record=1"
    ):
        fields = json.loads(payload)
        chunk = DocumentChunk(
            page_content=fields.pop("content"), metadata=dict(fields, doc_id=chunk_id)
        )
        expected = {(str(u.kind), u.unit_index): u for u in build_retrieval_units(chunk)[1:]}
        seen = set()
        for es_id, kind, position, asset, ref, body in spool.execute(
            "SELECT id,kind,position,asset,ref,body FROM unit WHERE doc=? AND chunk=?",
            (doc, chunk_id),
        ):
            unit = expected.get((kind, position))
            if (unit is None or unit.asset_file_id != asset
                    or (ref is not None and ref != unit.return_chunk_id)
                    or (kind == "text" and body != unit.content)):
                emit({"type": "conflicting_unit", "index": index, "document_id": doc,
                      "chunk_id": chunk_id, "es_id": es_id})
                spool.execute("INSERT OR IGNORE INTO blocked VALUES (?)", (doc,))
                valid = False
            elif (kind, position) in seen:
                emit({"type": "duplicate_unit", "index": index, "document_id": doc,
                      "chunk_id": chunk_id, "es_id": es_id})
            seen.add((kind, position))
        for kind, position in sorted(expected.keys() - seen):
            emit({"type": "missing_unit", "index": index, "document_id": doc,
                  "chunk_id": chunk_id, "kind": kind, "unit_index": position})
            spool.execute("INSERT OR IGNORE INTO blocked VALUES (?)", (doc,))
            valid = False
    return valid


def _documents(runtime: ProcessRuntime, kb: uuid.UUID) -> Iterator[uuid.UUID]:
    cursor = None
    while True:
        stmt = select(Document.id).where(Document.kb_id == kb).order_by(Document.id).limit(500)
        if cursor is not None:
            stmt = stmt.where(Document.id > cursor)
        with runtime.database.sync_session() as db:
            page = list(db.scalars(stmt))
        if not page:
            return
        yield from page
        cursor = page[-1]


def _inspect_document(
    runtime: ProcessRuntime,
    spool: sqlite3.Connection,
    mode: str,
    kb: uuid.UUID,
    doc_id: uuid.UUID,
) -> tuple[dict, bool]:
    source = {}
    for chunk, payload in spool.execute(
        "SELECT chunk, payload FROM logical WHERE doc=? ORDER BY chunk", (str(doc_id),)
    ):
        values = json.loads(payload)
        values["asset_file_ids"] = tuple(values["asset_file_ids"])
        source[chunk] = ChunkData(**values)
    blocked = spool.execute("SELECT 1 FROM blocked WHERE doc=?", (str(doc_id),)).fetchone()
    bad_refs = []
    for key, data in source.items():
        for ref, role in ((data.parent_id, "parent"), (data.source_chunk_id, "source")):
            target = source.get(ref) if ref else None
            if ref and (target is None or target.chunk_type != role):
                bad_refs.append({"chunk_id": key, "reference_id": ref, "expected_type": role})
    with runtime.database.sync_session() as db, db.begin():
        if mode == "apply":
            document = document_for_update(db, doc_id, kb)
        else:
            document = db.get(Document, doc_id)
        if document is None or document.kb_id != kb:
            return {"type": "document_changed"}, False
        target = {row.chunk_id: row for row in db.scalars(chunk_rows(doc_id))}
        missing = sorted(source.keys() - target.keys())
        extra = sorted(key for key in target.keys() - source.keys() if not target[key].deleted)
        different = sorted(
            key
            for key in source.keys() & target.keys()
            if source[key] != ChunkData.from_row(target[key])
            or target[key].deleted
            or target[key].knowledge_id != kb
            or target[key].revision != 0
            or target[key].index_status != ("not_required" if source[key].pg_only else "done")
            or target[key].indexed_revision != (None if source[key].pg_only else 0)
        )
        pending = sorted(
            key
            for key, row in target.items()
            if row.index_status != "not_required"
            and (row.index_status != "done" or row.indexed_revision != row.revision)
        )
        protected = sorted(key for key, row in target.items() if row.deleted or row.revision > 0)
        active = (
            document.active_batch_id is not None or document.chunks_delete_requested_at is not None
        )
        valid = not any((blocked, bad_refs, extra, different, pending, active, protected))
        inserted = 0
        if mode == "apply" and valid:
            for key in missing:
                insert_chunk(db, document, source[key], historical=True)
            document.chunks_initialized = True
            inserted = len(missing)
        if mode == "verify":
            valid = valid and not missing and (not source or document.chunks_initialized)
        return {
            "source": len(source),
            "pg": len(target),
            "missing": missing,
            "extra": extra,
            "different": different,
            "bad_references": bad_refs,
            "pending": pending,
            "protected": protected,
            "initialized": document.chunks_initialized,
            "blocked": bool(blocked),
            "active": active,
            "inserted": inserted,
        }, valid


def run_backfill(
    runtime: ProcessRuntime, mode: str, kb_id: uuid.UUID | None, emit: Callable[[dict], None],
    *, confirm_empty_indexes: tuple[uuid.UUID, ...] = (),
) -> int:
    with runtime.database.sync_session() as db:
        stmt = select(Knowledge.id, Knowledge.chunk_index_name).where(Knowledge.type != "Folder")
        if kb_id is not None:
            stmt = stmt.where(Knowledge.id == kb_id)
        active = dict(db.execute(stmt).all())
        ids = set(active)
    if kb_id is not None and kb_id not in ids:
        emit({"type": "knowledge_not_found", "knowledge_id": str(kb_id)})
        return 1
    if kb_id is None:
        client = runtime.elasticsearch.sync_client()
        indexes = client.indices.get(index="vector_index_*_node", allow_no_indices=True)
        for index in indexes:
            if match := INDEX_PATTERN.fullmatch(index):
                ids.add(uuid.UUID(match[1]))

    ok = True
    for kb in sorted(ids):
        try:
            # 先完整扫描再写 PG，避免 PIT 中断时把缺失页当成零块。
            with tempfile.TemporaryDirectory(prefix="chunk-backfill-") as scratch:
                with sqlite3.connect(Path(scratch) / "snapshot.sqlite") as spool:
                    _prepare_spool(spool)
                    index = active.get(kb) or collection_name_for_knowledge(kb)
                    result = _read_index(
                        runtime, spool, kb, emit, index, kb in confirm_empty_indexes
                    )
                    if result is None:
                        ok = False
                        continue
                    ok = ok and result
                    for doc_id in _documents(runtime, kb):
                        result, valid = _inspect_document(runtime, spool, mode, kb, doc_id)
                        emit({"knowledge_id": str(kb), "document_id": str(doc_id), **result})
                        ok = valid and ok
        except Exception as exc:
            # 数据行可能包含原文，机器报告只输出身份及异常类型。
            logger.error("历史分块读取或回填失败 knowledge_id=%s type=%s", kb, type(exc).__name__)
            emit(
                {
                    "knowledge_id": str(kb),
                    "type": "scan_or_apply_failed",
                    "error_type": type(exc).__name__,
                }
            )
            ok = False
    return int(not ok)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "apply", "verify"))
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--knowledge-id", type=uuid.UUID)
    scope.add_argument("--all", action="store_true")
    parser.add_argument("--confirm-empty-index", type=uuid.UUID, action="append", default=[],
                        help="逐库确认环境、映射及该库从未产出索引，仅填已核实的知识库 ID")
    args = parser.parse_args()
    runtime = get_worker_runtime()
    try:
        return run_backfill(
            runtime,
            args.mode,
            args.knowledge_id,
            lambda record: print(json.dumps(record, ensure_ascii=False), flush=True),
            confirm_empty_indexes=tuple(args.confirm_empty_index),
        )
    finally:
        runtime.close_sync()


if __name__ == "__main__":
    raise SystemExit(main())
