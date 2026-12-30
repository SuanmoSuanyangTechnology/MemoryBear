"""冻结窗口内的历史分块迁移。migrate 按备份核验并清理，plan/verify 只读，apply 仅补 PG。"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import asdict
from itertools import batched
from pathlib import Path

from elasticsearch import NotFoundError
from sqlalchemy import select, text, tuple_
from sqlalchemy.exc import OperationalError

from ..application.runtime import ProcessRuntime, get_worker_runtime
from ..models.owned import Chunk, ChunkIndexBuild, Document, DocumentParserConfig, Knowledge
from ..models.owned.chunk_jobs import KNN_BUSY
from ..rag.models.chunk import DocumentChunk
from ..rag.models.retrieval_unit import build_retrieval_units
from ..rag.vdb.snapshot import iter_snapshot
from ..rag.vdb.vector_store import collection_name_for_knowledge
from ..repositories.chunks import (
    CHUNK_TYPES,
    PARENT_CHILD_TYPES,
    ChunkData,
    InvalidChunk,
    checked_text,
    integer_field,
)
from . import chunk_audit as audit

logger = logging.getLogger(__name__)
INDEX_PATTERN = re.compile(r"vector_index_([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})_node")
LOGICAL_KINDS = (None, "chunk_record")


def _identity(value: object, field: str) -> uuid.UUID:
    if not isinstance(value, str):
        raise InvalidChunk(field)
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise InvalidChunk(field) from exc


def _edited_qa(source, metadata, version, revision):
    """旧版单条编辑只更新顶层问答与正文，不会重写 metadata 内的初始值。"""
    return (
        not revision
        and source.get("unit_kind") is None
        and source.get("chunk_type") == "qa"
        and isinstance(version, int) and version >= 1
        and source.get("question") == source.get("page_content")
        and all(
            isinstance(record.get(field), str) and record[field].strip()
            for record in (source, metadata)
            for field in ("question", "answer")
        )
        and (
            version > 1
            or (
                source["answer"] == metadata["answer"]
                and source["question"].startswith(metadata["question"])
                and source["question"][len(metadata["question"]):].strip() != ""
            )
        )
    )


def _fixed_fields(source: dict, metadata: dict, key: str) -> ChunkData:
    body = source.get("page_content")
    if not isinstance(body, str):
        raise InvalidChunk("page_content")
    fields = dict(metadata, doc_id=key)
    # 历史召回按 status=1 查询。缺失 status 的旧行保持不可召回。
    fields.setdefault("status", 0)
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
            doc TEXT, chunk TEXT, payload TEXT, record INT, revision INTEGER, es_id TEXT,
            PRIMARY KEY(doc, chunk)
        );
        CREATE TABLE unit (doc TEXT, chunk TEXT, id TEXT UNIQUE, kind TEXT, position INT,
            asset TEXT, ref TEXT, body TEXT, revision INTEGER, PRIMARY KEY(doc, chunk, id));
        CREATE TABLE snapshot (id TEXT PRIMARY KEY, seq INTEGER, term INTEGER);
        CREATE TABLE blocked (doc TEXT PRIMARY KEY);
        CREATE TABLE deferred (doc TEXT PRIMARY KEY);
        CREATE TABLE residual (doc TEXT, chunk TEXT, id TEXT PRIMARY KEY, reason TEXT);
        CREATE INDEX ix_residual_key ON residual(doc, chunk);
        CREATE TABLE protected_unit (id TEXT PRIMARY KEY);
        CREATE TABLE legacy_child (doc TEXT, chunk TEXT, parent TEXT, PRIMARY KEY(doc, chunk));
        CREATE TABLE qa_link (doc TEXT, chunk TEXT, ref TEXT, PRIMARY KEY(doc, chunk));
        CREATE TABLE duplicate (doc TEXT, chunk TEXT, id TEXT PRIMARY KEY);
        CREATE TABLE keeper (id TEXT PRIMARY KEY, keep_id TEXT);
        CREATE TABLE old_binding (id TEXT PRIMARY KEY, owner TEXT, file TEXT, current_file TEXT);
    """)


def _separate_exceptions(spool, emit, index):
    # 单元可能在 PIT 的另一页。先按整篇隔离冲突，再按同文档的逻辑 ID 找关联单元。
    for table in ("logical", "unit", "residual"):
        spool.execute(f"DELETE FROM {table} WHERE doc IN (SELECT doc FROM deferred)")
    conflicts = spool.execute("""
        SELECT DISTINCT r.doc, r.chunk FROM residual r
        JOIN logical l ON l.doc=r.doc AND l.chunk=r.chunk
    """).fetchall()
    for doc, key in conflicts:
        emit({"index": index, "document_id": doc, "chunk_id": key,
              "type": "conflicting_hierarchy"})
    if conflicts:
        return False
    spool.execute("""
        INSERT INTO residual(doc, chunk, id, reason)
        SELECT u.doc, u.chunk, u.id, 'non_hierarchical_unit'
        FROM unit u WHERE EXISTS (
            SELECT 1 FROM residual r WHERE r.doc=u.doc AND r.chunk=u.chunk
        )
    """)
    if spool.execute("SELECT 1 FROM protected_unit JOIN residual USING(id) LIMIT 1").fetchone():
        emit({"type": "protected_hierarchy_unit", "index": index})
        return False
    spool.execute("DELETE FROM unit WHERE id IN (SELECT id FROM residual)")
    return True


def _register_duplicates(spool):
    # 等整篇待确认项和混合块处理完，再登记重复副本，不能连带删除保留块的检索单元。
    spool.execute("""
        INSERT INTO keeper
        SELECT d.id,l.es_id FROM duplicate d JOIN logical l ON l.doc=d.doc AND l.chunk=d.chunk
    """)
    spool.execute("""
        INSERT INTO residual
        SELECT d.doc,d.chunk,d.id,'duplicate' FROM duplicate d JOIN keeper k ON k.id=d.id
    """)


def _pg_chunk_keys(db, keys):
    """只查询主键。父块通常仅存于 PG，一次查询覆盖一组父子引用。"""
    found = set()
    for page in batched(keys, 500):
        stmt = select(Chunk.document_id, Chunk.chunk_id).where(
            tuple_(Chunk.document_id, Chunk.chunk_id).in_(page)
        )
        found.update((doc, key) for doc, key in db.execute(stmt))
    return found


def _separate_orphan_children(runtime, spool):
    # 等待所有 PIT 页读完。父块可能排在子块之后，或仅保存在 PG。
    candidates = spool.execute("""
        SELECT c.doc,c.chunk,c.parent,child.es_id FROM legacy_child c
        JOIN logical child ON child.doc=c.doc AND child.chunk=c.chunk
        LEFT JOIN logical parent ON parent.doc=c.doc AND parent.chunk=c.parent
        WHERE parent.chunk IS NULL
    """).fetchall()
    if not candidates:
        return
    with runtime.database.sync_session() as db:
        parents = _pg_chunk_keys(db, {(uuid.UUID(d), p) for d, _, p, _ in candidates})
    for doc, chunk, parent, es_id in candidates:
        if (uuid.UUID(doc), parent) in parents:
            continue
        spool.execute(
            "INSERT INTO residual VALUES (?, ?, ?, 'orphan_child')", (doc, chunk, es_id)
        )
        spool.execute("""
            INSERT INTO residual
            SELECT doc, chunk, id, 'orphan_child_unit' FROM unit WHERE doc=? AND chunk=?
        """, (doc, chunk))
        for table in ("logical", "unit"):
            spool.execute(f"DELETE FROM {table} WHERE doc=? AND chunk=?", (doc, chunk))


def _standalone_qa(runtime, spool, emit):
    # 只在整库扫描后处理。不同文档的同名块不是来源，PG 专属来源仍然有效。
    missing = spool.execute("""
        SELECT q.doc,q.chunk,q.ref,l.es_id,l.payload
        FROM qa_link q JOIN logical l ON l.doc=q.doc AND l.chunk=q.chunk
        LEFT JOIN logical s ON s.doc=q.doc AND s.chunk=q.ref
        WHERE s.chunk IS NULL
    """)
    for page in batched(missing, 500):
        with runtime.database.sync_session() as db:
            present = _pg_chunk_keys(db, {(uuid.UUID(d), r) for d, _, r, _, _ in page})
        for doc, chunk, ref, es_id, payload in page:
            if (uuid.UUID(doc), ref) in present:
                continue
            fields = json.loads(payload)
            fields["source_chunk_id"] = None
            spool.execute(
                "UPDATE logical SET payload=? WHERE doc=? AND chunk=?",
                (json.dumps(fields, ensure_ascii=True, sort_keys=True), doc, chunk),
            )
            units = [r[0] for r in spool.execute(
                "SELECT id FROM unit WHERE doc=? AND chunk=? ORDER BY id", (doc, chunk)
            )]
            emit({
                "type": "standalone_qa", "document_id": doc, "chunk_id": chunk,
                "source_chunk_id": ref, "es_id": es_id, "units": units,
            })


def _read_index(
    runtime: ProcessRuntime,
    spool: sqlite3.Connection,
    kb: uuid.UUID,
    emit: Callable[[dict], None],
    index: str,
    confirm_empty: bool,
    *,
    release: bool = False,
    document_id: uuid.UUID | None = None,
    on_page: Callable[[int], None] | None = None,
) -> bool | None:
    client = runtime.elasticsearch.sync_client()
    if not client.indices.exists(index=index):
        emit(
            {
                "knowledge_id": str(kb),
                "index": index,
                "type": "index_absent",
                "confirmed_empty": confirm_empty,
            }
        )
        return True if confirm_empty else None

    valid = True
    defaults_seen = {}
    legacy_cleanup = release and index == collection_name_for_knowledge(kb)
    query = {"term": {"metadata.document_id": str(document_id)}} if document_id else None
    source_rows = iter_snapshot(client, index, query=query, include_version=True)
    for page in batched(source_rows, 500):
        if on_page:
            on_page(len(page))
        records = []
        for hit in page:
            spool.execute(
                "INSERT INTO snapshot VALUES (?,?,?)",
                (hit["_id"], hit["_seq_no"], hit["_primary_term"]),
            )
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
            if document_id is not None and doc != document_id:
                raise StopLibrary("document_scope_changed")
            records.append((doc, record_kb, es_id, source, metadata, hit.get("_version")))

        with runtime.database.sync_session() as db:
            owners = {
                row.id: row
                for row in db.execute(
                    select(Document.id, Document.kb_id, Document.file_id,
                           DocumentParserConfig.chunk_method)
                    .outerjoin(
                        DocumentParserConfig, DocumentParserConfig.document_id == Document.id
                    )
                    .where(Document.id.in_({row[0] for row in records}))
                )
            }
        for doc, record_kb, es_id, source, metadata, version in records:
            key = str(doc)
            identity = {"index": index, "document_id": key, "es_id": es_id}
            # 物理索引与记录本身必须一致，否则无法确认应该清理哪一边。
            misplaced = doc in owners and owners[doc].kb_id != kb
            if record_kb != kb or (misplaced and not legacy_cleanup):
                emit({**identity, "type": "knowledge_mismatch"})
                spool.execute("INSERT OR IGNORE INTO blocked VALUES (?)", (key,))
                valid = False
                continue
            if doc not in owners:
                emit({**identity, "type": "deleted_document_residual"})
                if release:
                    spool.execute(
                        "INSERT INTO residual VALUES (?, NULL, ?, 'missing_document')",
                        (key, es_id),
                    )
                else:
                    valid = False
                continue
            try:
                owner = owners[doc]
                file_id = owner.file_id
                if release and (misplaced or metadata.get("file_id") is not None):
                    file_id = _identity(metadata.get("file_id"), "file_id")
                replaced = file_id != owner.file_id
                if replaced and (misplaced or not legacy_cleanup):
                    raise InvalidChunk("file_id")
                chunk_id = _source_key(source, metadata)
                revision = integer_field(source.get("content_revision", 0), "content_revision")
                kind = source.get("unit_kind")
                if misplaced or replaced:
                    # 错库与旧文件引用分开核实。仅清理旧索引的物理记录，不修改文档或原件。
                    if revision or es_id.startswith(("pg1:p:", "pg1:u:")):
                        raise InvalidChunk("protected_binding")
                    if kind not in (*LOGICAL_KINDS, "text", "image"):
                        raise InvalidChunk("unit_kind")
                    reason = "wrong_library" if misplaced else "replaced_file"
                    if kind in ("text", "image"):
                        reason += "_unit"
                    spool.execute(
                        "INSERT INTO old_binding VALUES (?, ?, ?, ?)",
                        (es_id, str(owner.kb_id), str(file_id), str(owner.file_id)),
                    )
                    spool.execute(
                        "INSERT INTO residual VALUES (?, ?, ?, ?)", (key, chunk_id, es_id, reason)
                    )
                    continue
                if release and owner.chunk_method is None:
                    raise InvalidChunk("chunk_method")
                if kind in ("text", "image"):
                    position = integer_field(source.get("unit_index", 0), "unit_index")
                    # 单元正文只在快照里逐字比对。历史 JSON 字符串可包含 NUL，
                    # 不应按 PG 文本列规则拒绝，也不能删字符后宣称内容相同。
                    if release and (revision or source.get("chunk_type") in PARENT_CHILD_TYPES
                                    or metadata.get("chunk_type") in PARENT_CHILD_TYPES):
                        spool.execute("INSERT INTO protected_unit VALUES (?)", (es_id,))
                    unit_body = source.get("page_content")
                    if unit_body is not None and not isinstance(unit_body, str):
                        raise InvalidChunk("page_content")
                    spool.execute(
                        "INSERT INTO unit VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            key,
                            chunk_id,
                            es_id,
                            kind,
                            position,
                            checked_text(source.get("asset_file_id"), "asset_file_id"),
                            checked_text(source.get("return_chunk_id"), "return_chunk_id"),
                            unit_body,
                            revision,
                        ),
                    )
                    continue
                if kind not in LOGICAL_KINDS:
                    raise InvalidChunk("unit_kind")
                if kind == "chunk_record" and source.get("unit_index", 0) != 0:
                    raise InvalidChunk("unit_index")
                role = source.get("chunk_type", metadata.get("chunk_type"))
                if ("chunk_type" in source and "chunk_type" in metadata
                        and role != metadata["chunk_type"]):
                    raise InvalidChunk("chunk_type")
                if owner.chunk_method == "parent_child" and role not in PARENT_CHILD_TYPES:
                    if not release or revision or (role is not None and role not in CHUNK_TYPES):
                        raise InvalidChunk("chunk_type")
                    spool.execute(
                        "INSERT INTO residual VALUES (?, ?, ?, 'non_hierarchical')",
                        (key, chunk_id, es_id),
                    )
                    emit({**identity, "type": "non_hierarchical", "chunk_id": chunk_id})
                    continue
                if role == "qa" and any(
                    field in source and field in metadata and source[field] != metadata[field]
                    for field in ("question", "answer")
                ):
                    if _edited_qa(source, metadata, version, revision):
                        metadata = dict(
                            metadata, question=source["question"], answer=source["answer"]
                        )
                        emit({**identity, "type": "edited_qa", "chunk_id": chunk_id})
                    elif release:
                        # 初次写入就冲突或证据不足，仍保留整篇文档待核实。
                        spool.execute("INSERT OR IGNORE INTO deferred VALUES (?)", (key,))
                        emit({**identity, "type": "qa_conflict", "chunk_id": chunk_id})
                        continue
                defaults = [f for f in ("sort_id", "status", "is_enabled") if f not in metadata]
                for field in defaults:
                    defaults_seen[field] = defaults_seen.get(field, 0) + 1
                data = _fixed_fields(source, metadata, chunk_id)
                payload = _payload(data)
            except InvalidChunk as exc:
                emit({**identity, "type": "invalid_chunk", "field": exc.field})
                spool.execute("INSERT OR IGNORE INTO blocked VALUES (?)", (key,))
                valid = False
                continue
            old = spool.execute(
                "SELECT payload, record, revision, es_id FROM logical WHERE doc=? AND chunk=?",
                (key, chunk_id),
            ).fetchone()
            if old is None:
                if (
                    legacy_cleanup and not revision and role == "qa" and data.source_chunk_id
                    and data.question and data.question.strip()
                    and data.answer and data.answer.strip()
                    and not es_id.startswith(("pg1:p:", "pg1:u:"))
                ):
                    spool.execute(
                        "INSERT INTO qa_link VALUES (?, ?, ?)",
                        (key, chunk_id, data.source_chunk_id),
                    )
                if (
                    legacy_cleanup and role == "child"
                    and owner.chunk_method == "parent_child" and not revision
                ):
                    spool.execute(
                        "INSERT INTO legacy_child VALUES (?, ?, ?)",
                        (key, chunk_id, data.parent_id),
                    )
                spool.execute(
                    "INSERT INTO logical VALUES (?, ?, ?, ?, ?, ?)",
                    (key, chunk_id, payload, int(kind == "chunk_record"), revision, es_id),
                )
            else:
                duplicate = old[:3] == (payload, int(kind == "chunk_record"), revision)
                if (
                    legacy_cleanup and duplicate and not revision
                    and not any(i.startswith(("pg1:p:", "pg1:u:")) for i in (old[3], es_id))
                ):
                    # 物理 ID 的选择不能依赖 PIT 返回顺序。完整字段及向量在清理前另核。
                    keep, remove = sorted((old[3], es_id), key=lambda i: (i != chunk_id, i))
                    spool.execute(
                        "UPDATE logical SET es_id=? WHERE doc=? AND chunk=?", (keep, key, chunk_id)
                    )
                    spool.execute(
                        "INSERT INTO duplicate VALUES (?, ?, ?)", (key, chunk_id, remove)
                    )
                    continue
                emit(
                    {
                        **identity,
                        "chunk_id": chunk_id,
                        "type": "duplicate" if duplicate else "conflicting_duplicate",
                    }
                )
                valid = False

    if defaults_seen:
        emit({"type": "default_fields", "counts": defaults_seen})
    if release:
        valid = _separate_exceptions(spool, emit, index) and valid
        if valid:
            _register_duplicates(spool)
            _separate_orphan_children(runtime, spool)
            _standalone_qa(runtime, spool, emit)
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
    for doc, chunk_id, payload, revision in spool.execute(
        "SELECT doc, chunk, payload, revision FROM logical WHERE record=1"
    ):
        fields = json.loads(payload)
        chunk = DocumentChunk(
            page_content=fields.pop("content"), metadata=dict(fields, doc_id=chunk_id)
        )
        expected = {(str(u.kind), u.unit_index): u for u in build_retrieval_units(chunk)[1:]}
        seen = set()
        for es_id, kind, position, asset, ref, body, unit_rev in spool.execute(
            "SELECT id,kind,position,asset,ref,body,revision FROM unit WHERE doc=? AND chunk=?",
            (doc, chunk_id),
        ):
            unit = expected.get((kind, position))
            if (
                unit is None
                or revision != unit_rev
                or unit.asset_file_id != asset
                or (ref is not None and ref != unit.return_chunk_id)
                or (kind == "text" and body != unit.content)
            ):
                emit(
                    {
                        "type": "conflicting_unit",
                        "index": index,
                        "document_id": doc,
                        "chunk_id": chunk_id,
                        "es_id": es_id,
                    }
                )
                spool.execute("INSERT OR IGNORE INTO blocked VALUES (?)", (doc,))
                valid = False
            elif (kind, position) in seen:
                valid = False
                emit(
                    {
                        "type": "duplicate_unit",
                        "index": index,
                        "document_id": doc,
                        "chunk_id": chunk_id,
                        "es_id": es_id,
                    }
                )
            seen.add((kind, position))
        for kind, position in sorted(expected.keys() - seen):
            emit(
                {
                    "type": "missing_unit",
                    "index": index,
                    "document_id": doc,
                    "chunk_id": chunk_id,
                    "kind": kind,
                    "unit_index": position,
                }
            )
            spool.execute("INSERT OR IGNORE INTO blocked VALUES (?)", (doc,))
            valid = False
    return valid


class StopLibrary(Exception):
    def __init__(self, reason: str, status: str = "blocked"):
        super().__init__(reason)
        self.status = status


def _scope(db, kb_id, *, lock=False):
    kb = db.get(Knowledge, kb_id, with_for_update={"nowait": True} if lock else None)
    if not audit.eligible(kb):
        raise StopLibrary("inactive_or_folder", "skipped")
    index = kb.chunk_index_name or collection_name_for_knowledge(kb_id)
    job = db.get(ChunkIndexBuild, kb_id)
    docs = audit.documents(db, kb_id, lock=lock)
    stamp = audit.library_stamp(kb, job, docs)
    return index, stamp, docs, job


def index_uuid(client, index):
    try:
        settings = client.indices.get_settings(index=index, name="index.uuid")
    except NotFoundError:
        return None
    if len(settings) != 1 or index not in settings:
        raise StopLibrary("physical_index_required")
    return settings[index]["settings"]["index"]["uuid"]


def _environment(runtime):
    s = runtime.settings
    return {
        "pg": audit.fingerprint((s.db_host, s.db_port, s.db_name)),
        "cluster": runtime.elasticsearch.sync_client().info()["cluster_uuid"],
    }


def _snapshot_digest(spool):
    digest = hashlib.sha256()
    for row in spool.execute("SELECT id,seq,term FROM snapshot ORDER BY id"):
        digest.update(json.dumps(row).encode())
    return digest.hexdigest()


def _check_all(db, spool, docs, *, projection, verify, legacy, confirm_empty, emit,
               idle_legacy=frozenset()):
    valid = True
    writes = []
    for doc in docs:
        check = audit.inspect_document(
            db,
            spool,
            doc,
            projection=projection,
            verify=verify,
            legacy_index=legacy,
            release=projection and doc.id in idle_legacy,
            confirm_empty=confirm_empty,
        )
        valid &= check.valid
        if check.write:
            writes.append(doc)
        emit(check.details)
    return valid, writes


def _run_one(runtime, kb_id, mode, spool, emit, record, *, projection, confirm_empty, expected):
    idle = audit.idle_legacy_documents(runtime, kb_id) if projection else frozenset()
    with runtime.database.sync_session() as db:
        index, stamp, docs, job = _scope(db, kb_id)
        has_count = any((d.chunk_num or 0) > 0 for d in docs)
        initialized = bool(docs) and all(d.chunks_initialized for d in docs)
        legacy = index == collection_name_for_knowledge(kb_id)
        # 原始历史库允许补回未写入的零修订。切换过或已有线上写入的库只检查投影。
        if mode != "verify":
            online = select(Chunk.chunk_id).where(
                Chunk.knowledge_id == kb_id,
                (Chunk.revision > 0) | Chunk.deleted.is_(True) | Chunk.batch_id.is_not(None),
            )
            projection = not legacy or job is not None or bool(db.scalar(select(online.exists())))
        record.update(
            index=index, pg_stamp=stamp, check="projection" if projection else "historical"
        )
        if job and job.status in ("pending", *KNN_BUSY) and mode == "apply" and not projection:
            raise StopLibrary("index_build_busy", "retryable")
        reason = audit.processing(db, kb_id, idle_legacy=idle)
        if reason:
            raise StopLibrary(reason, "blocked" if reason == "projection_failed" else "retryable")
    client = runtime.elasticsearch.sync_client()
    record["index_uuid"] = index_uuid(client, index)
    if expected:
        if any(expected.get(field) != record[field] for field in ("index", "index_uuid")):
            raise StopLibrary("stale_manifest")
        if expected.get("pg_stamp") != stamp or expected.get("check") != record["check"]:
            # 同一清单重跑只可验证已完成的数据，不能再借旧清单补写。
            if not initialized:
                raise StopLibrary("stale_manifest")
            projection = True
            record["check"] = "projection"
    if not docs and not record["index_uuid"]:
        return "empty"
    if not record["index_uuid"] and has_count:
        raise StopLibrary("missing_index_with_chunks")
    if not record["index_uuid"] and not confirm_empty:
        raise StopLibrary("index_absent")
    ok = _read_index(runtime, spool, kb_id, emit, index, confirm_empty)
    if not ok and mode != "plan":
        raise StopLibrary("invalid_snapshot")
    record["snapshot"] = _snapshot_digest(spool)
    if expected and expected.get("snapshot") != record["snapshot"]:
        raise StopLibrary("snapshot_changed")
    if record["index_uuid"] != index_uuid(client, index):
        raise StopLibrary("index_changed", "retryable")

    # 预检、写入、复核共用快照，进入写事务后不再访问 ES。
    writing = mode == "apply" and not projection
    with runtime.database.sync_session() as db, db.begin():
        if writing:
            db.execute(text("SET LOCAL lock_timeout = '2s'"))
        _, current, docs, _ = _scope(db, kb_id, lock=writing)
        if current != stamp:
            raise StopLibrary("documents_changed", "retryable")
        if writing and (reason := audit.processing(db, kb_id)):
            raise StopLibrary(reason, "retryable")
        valid, writes = _check_all(
            db,
            spool,
            docs,
            projection=projection,
            verify=mode == "verify",
            idle_legacy=idle,
            legacy=legacy,
            confirm_empty=confirm_empty,
            emit=emit,
        )
        if not ok or not valid:
            raise StopLibrary("invalid_snapshot" if not ok else "document_check_failed")
        if not docs:
            return "empty"
        if mode == "verify":
            return "success"
        if projection or not writes:
            return "already_migrated"
        if mode == "plan":
            return "success"
        inserted = sum(audit.write_document(db, spool, doc) for doc in writes)
        before = audit.document_stamp(docs)
        db.expire_all()
        verified = audit.documents(db, kb_id, lock=True)
        if before != audit.document_stamp(verified):
            raise StopLibrary("documents_changed", "retryable")
        valid, remaining = _check_all(
            db,
            spool,
            verified,
            projection=False,
            verify=True,
            legacy=legacy,
            confirm_empty=confirm_empty,
            emit=lambda _: None,
        )
        if not valid or remaining:
            raise StopLibrary("write_verification_failed", "failed")
    record["inserted"] = inserted
    return "success"


def inspect_library(
    runtime, kb_id, mode, emit, *, projection=False, confirm_empty=False, expected=None
):
    record = {
        "knowledge_id": str(kb_id),
        "inserted": 0,
        "documents": 0,
        "source": 0,
        "count_mismatches": 0,
        "blocked_documents": 0,
        "issues": {},
    }

    def report(event):
        if "source" in event:
            record["documents"] += 1
            record["source"] += event["source"]
            record["count_mismatches"] += int(event["count_mismatch"])
            record["blocked_documents"] += int(event["blocked"])
            if event["blocked"] or event["count_mismatch"] or event["kept_empty"]:
                record.setdefault("review", []).append(
                    {key: event[key] for key in (
                        "document_id", "recorded", "counted", "issues", "kept_empty"
                    )}
                )
        for reason in event.get("issues", []) + ([event["type"]] if "type" in event else []):
            record["issues"][reason] = record["issues"].get(reason, 0) + 1
        emit({**event, "knowledge_id": str(kb_id)})

    try:
        with tempfile.TemporaryDirectory(prefix="chunk-backfill-") as scratch:
            with sqlite3.connect(Path(scratch) / "snapshot.sqlite") as spool:
                _prepare_spool(spool)
                record["status"] = _run_one(
                    runtime,
                    kb_id,
                    mode,
                    spool,
                    report,
                    record,
                    projection=projection,
                    confirm_empty=confirm_empty,
                    expected=expected,
                )
    except StopLibrary as exc:
        record.update(status=exc.status, reason=str(exc))
    except Exception as exc:
        retry = isinstance(exc, OperationalError) and getattr(exc.orig, "sqlstate", "") in {
            "55P03",
            "40P01",
            "40001",
        }
        record.update(status="retryable" if retry else "failed", reason=type(exc).__name__)
        logger.error("分块迁移未完成 knowledge_id=%s type=%s", kb_id, type(exc).__name__)
    return record


BAD_STATES = {"blocked", "failed", "retryable"}


def _targets(runtime, kb_id, manifest, emit):
    if manifest is not None:
        if manifest["environment"] != _environment(runtime):
            raise ValueError("迁移清单的 PG 或 ES 环境不一致")
        return {
            uuid.UUID(row["knowledge_id"]): row
            for row in manifest["libraries"]
            if row["status"] == "success"
        }
    if kb_id is not None:
        return {kb_id: None}
    with runtime.database.sync_session() as db:
        ids = set(
            db.scalars(
                select(Knowledge.id).where(
                    Knowledge.status == 1,
                    Knowledge.type != "Folder",
                )
            )
        )
        known = set(db.scalars(select(Knowledge.id)))
    # 仅审计孤立索引，绝不把 ES 枚举结果加入迁移范围。
    client = runtime.elasticsearch.sync_client()
    for index in client.indices.get(index="vector_index_*_node", allow_no_indices=True):
        match = INDEX_PATTERN.fullmatch(index)
        if match and uuid.UUID(match[1]) not in known:
            emit({"type": "orphan_index", "index": index})
    return {key: None for key in sorted(ids)}


def run_backfill(
    runtime: ProcessRuntime,
    mode: str,
    kb_id: uuid.UUID | None,
    emit: Callable[[dict], None],
    *,
    confirm_empty_indexes: tuple[uuid.UUID, ...] = (),
    projection=False,
    manifest=None,
    report_path: Path | None = None,
) -> int:
    if mode not in {"plan", "apply", "verify"} or projection and mode != "verify":
        raise ValueError("不支持的迁移动作")
    if manifest is not None and (mode != "apply" or kb_id is not None):
        raise ValueError("仅 apply 可使用迁移清单")
    targets = _targets(runtime, kb_id, manifest, emit)
    if not set(confirm_empty_indexes).issubset(targets):
        raise ValueError("空索引确认超出本次范围")
    receipt = {"format": 1, "action": mode, "environment": _environment(runtime), "libraries": []}
    failed = False
    for key, expected in targets.items():
        row = inspect_library(
            runtime,
            key,
            mode,
            emit,
            projection=projection,
            confirm_empty=key in confirm_empty_indexes
            or bool(expected and expected.get("confirm_empty")),
            expected=expected,
        )
        if key in confirm_empty_indexes:
            row["confirm_empty"] = True
        failed |= row["status"] in BAD_STATES
        emit({"type": "library_result", **row})
        receipt["libraries"].append(row)
    if report_path:
        receipt["sha256"] = audit.fingerprint(receipt)
        with tempfile.NamedTemporaryFile(dir=report_path.parent, mode="w", delete=False) as file:
            json.dump(receipt, file, ensure_ascii=False, indent=2)
        os.replace(file.name, report_path)
    return int(failed)


def load_manifest(path):
    receipt = json.loads(path.read_text(encoding="utf-8"))
    digest = receipt.pop("sha256", None)
    if (
        digest != audit.fingerprint(receipt)
        or receipt.get("format") != 1
        or receipt.get("action") != "plan"
    ):
        raise ValueError("迁移清单不完整、已修改或不是 plan 输出")
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "apply", "verify", "migrate"))
    parser.add_argument("--dry-run", action="store_true", help="migrate 只预检，不改动 PG 或 ES")
    parser.add_argument("--repository", help="已完成备份的 ES 快照仓库")
    parser.add_argument("--snapshot", help="冻结后创建的 ES 快照名")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--knowledge-id", type=uuid.UUID)
    scope.add_argument("--all", action="store_true")
    scope.add_argument("--manifest", type=Path)
    parser.add_argument("--mode", dest="check", choices=("historical", "projection"))
    parser.add_argument("--report", type=Path)
    parser.add_argument(
        "--confirm-empty-index",
        type=uuid.UUID,
        action="append",
        default=[],
        help="仅对已确认从未产出数据的空库使用",
    )
    args = parser.parse_args()
    if args.mode == "migrate":
        if not args.report or args.confirm_empty_index or args.manifest:
            parser.error("migrate 需要新报告路径，范围使用 --all 或 --knowledge-id")
        if bool(args.repository) != bool(args.snapshot):
            parser.error("--repository 与 --snapshot 必须成对提供")
        if not args.dry_run and not (args.repository and args.snapshot):
            parser.error("执行前请停止写入，指定成功的 ES 备份 --repository 和 --snapshot")
    elif args.dry_run or args.snapshot or args.repository:
        parser.error("--dry-run、--snapshot 和 --repository 仅供 migrate 使用")
    if args.check and args.mode != "verify":
        parser.error("--mode 只能用于 verify")
    if args.manifest and (args.mode != "apply" or args.confirm_empty_index):
        parser.error("清单只允许用于 apply，空库确认应在 plan 阶段完成")
    if args.report and (not args.report.parent.is_dir() or args.report.exists()):
        parser.error("报告路径必须可用，不能覆盖已有文件")
    runtime = get_worker_runtime()
    try:
        if args.mode == "migrate":
            from .chunk_release import run_migration

            return run_migration(
                runtime, args.knowledge_id,
                lambda record: print(json.dumps(record, ensure_ascii=False), flush=True),
                report_path=args.report, repository=args.repository, snapshot=args.snapshot,
                dry_run=args.dry_run,
            )
        return run_backfill(
            runtime,
            args.mode,
            args.knowledge_id,
            lambda record: print(json.dumps(record, ensure_ascii=False), flush=True),
            confirm_empty_indexes=tuple(args.confirm_empty_index),
            projection=args.check == "projection",
            manifest=load_manifest(args.manifest) if args.manifest else None,
            report_path=args.report,
        )
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    finally:
        runtime.close_sync()


if __name__ == "__main__":
    raise SystemExit(main())
