"""历史迁入和活动投影共用分块定义，分别核对来源及检索副本。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, lazyload, selectinload

from ..models.owned import Chunk, ChunkCleanup, Document, Knowledge
from ..repositories.chunks import ChunkData, chunk_rows, insert_chunk, outstanding


def fingerprint(value) -> str:
    data = json.dumps(value, default=str, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def eligible(kb: Knowledge | None) -> bool:
    return kb is not None and kb.status == 1 and not kb.is_folder


def documents(db: Session, kb_id: uuid.UUID, *, lock=False):
    stmt = (
        select(Document)
        .options(lazyload("*"), selectinload(Document.configuration))
        .where(Document.kb_id == kb_id)
        .order_by(Document.id)
    )
    if lock:
        stmt = stmt.with_for_update(nowait=True).execution_options(populate_existing=True)
    return list(db.scalars(stmt))


def document_stamp(docs) -> str:
    return fingerprint(
        [
            (
                d.id,
                d.status,
                d.run,
                d.progress,
                d.chunk_num,
                d.updated_at,
                d.chunks_initialized,
                d.active_batch_id,
                d.file_id,
                d.parent_child_mode,
                d.last_completed_batch_id,
                d.chunks_delete_requested_at,
            )
            for d in docs
        ]
    )


def library_stamp(kb, job, docs):
    return fingerprint(
        (
            kb.chunk_index_name,
            kb.embedding_id,
            kb.index_strategy,
            kb.updated_at,
            (job.generation, job.status) if job else None,
            document_stamp(docs),
        )
    )


def processing(
    db: Session, kb_id: uuid.UUID, *, require_initialized=False, frozen_legacy=False
) -> str | None:
    """轻量准入，只查询存在性，不把历史数据搬进进程。"""
    docs = select(Document.id).where(Document.kb_id == kb_id)
    running = Document.run == 1
    if frozen_legacy:
        # 升级前的旧任务另查 Redis 领取状态。不得变更原任务状态或覆盖活动批次。
        running = running & Document.last_completed_batch_id.is_not(None)
    checks = [
        (
            "document_busy",
            docs.where(
                (Document.active_batch_id.is_not(None))
                | running
                | (Document.chunks_delete_requested_at.is_not(None))
            ),
        ),
        (
            "cleanup_pending",
            select(ChunkCleanup.document_id).where(
                ChunkCleanup.knowledge_id == kb_id, ChunkCleanup.completed_at.is_(None)
            ),
        ),
        (
            "projection_failed",
            select(Chunk.chunk_id).where(
                Chunk.knowledge_id == kb_id, Chunk.index_status == "failed"
            ),
        ),
        (
            "projection_pending",
            select(Chunk.chunk_id).where(Chunk.knowledge_id == kb_id, outstanding()),
        ),
    ]
    if require_initialized:
        checks.append(
            (
                "incomplete_backfill",
                docs.where(
                    Document.chunks_initialized.is_(False),
                    (Document.chunk_num > 0)
                    | select(Chunk.chunk_id)
                    .where(Chunk.document_id == Document.id, Chunk.deleted.is_(False))
                    .exists(),
                ),
            )
        )
    return next((name for name, stmt in checks if db.scalar(select(stmt.exists()))), None)


def snapshot_chunks(spool: sqlite3.Connection, doc_id: uuid.UUID):
    source = {}
    for key, payload, revision in spool.execute(
        "SELECT chunk,payload,revision FROM logical WHERE doc=?", (str(doc_id),)
    ):
        values = json.loads(payload)
        values["asset_file_ids"] = tuple(values["asset_file_ids"])
        source[key] = (ChunkData(**values), revision)
    return source


def broken_references(chunks: dict[str, ChunkData]) -> list[dict]:
    errors = []
    for key, data in chunks.items():
        for ref, role in ((data.parent_id, "parent"), (data.source_chunk_id, "source")):
            if ref and (ref not in chunks or chunks[ref].chunk_type != role):
                errors.append({"chunk_id": key, "reference_id": ref, "expected_type": role})
    return errors


@dataclass
class Check:
    details: dict
    valid: bool
    write: bool


def inspect_document(
    db, spool, doc, *, projection: bool, verify: bool, legacy_index: bool, confirm_empty: bool,
    release: bool = False,
) -> Check:
    """历史来源需要完整，运行态的父块及 QA 来源只要求在 PG 可定位。"""
    source = snapshot_chunks(spool, doc.id)
    rows = {row.chunk_id: row for row in db.scalars(chunk_rows(doc.id))}
    live = {k: ChunkData.from_row(r) for k, r in rows.items() if not r.deleted}
    incoming = {k: v for k, (v, _) in source.items()}
    expected = {k for k, v in live.items() if not (projection and v.pg_only)}
    absent = sorted(incoming.keys() - live.keys())
    extra = sorted(expected - incoming.keys())
    changed = sorted(
        k
        for k in incoming.keys() & live.keys()
        if incoming[k] != live[k]
        or rows[k].revision != source[k][1]
        or (projection and live[k].pg_only and not legacy_index)
    )
    stale = []
    for k, row in rows.items():
        local = row.deleted or live[k].pg_only
        aligned = row.index_status == "done" and row.indexed_revision == row.revision
        skipped = local and row.index_status == "not_required" and row.indexed_revision is None
        if row.knowledge_id != doc.kb_id or not (aligned or skipped):
            stale.append(k)
    protected = (
        []
        if projection
        else sorted(k for k, row in rows.items() if row.deleted or row.revision > 0)
    )
    refs = broken_references(live if projection else incoming)
    count = sum(c.counts for c in (live if projection else incoming).values())
    recorded = doc.chunk_num or 0
    issues = []
    # 旧计数本身不能证明正文存在。只有 ES 和 PG 都确实为空、未初始化、
    # 无活动写入的历史文档可以按原样保留，投影核验和既有 PG 数据仍严格检查。
    kept_empty = not projection and not doc.chunks_initialized and not incoming and not rows
    if recorded > 0 and not (live if projection else incoming) and not kept_empty:
        issues.append("missing_document_source")
    if not projection and any(rev != 0 for _, rev in source.values()):
        issues.append("source_has_live_revision")
    if projection and not doc.chunks_initialized and recorded > 0 and recorded != count:
        issues.append("unverified_count")
    if not doc.chunks_initialized and not incoming and not recorded and not confirm_empty:
        if doc.run != 0 or doc.progress != 1:
            issues.append("unconfirmed_empty")
    if (verify or projection) and not kept_empty and not doc.chunks_initialized and (
        incoming or live or recorded
    ):
        issues.append("not_initialized")
    if (doc.active_batch_id or doc.chunks_delete_requested_at
            or (doc.run == 1 and (not release or doc.last_completed_batch_id))):
        issues.append("document_busy")
    if spool.execute("SELECT 1 FROM blocked WHERE doc=?", (str(doc.id),)).fetchone():
        issues.append("blocked_source")
    if (verify or projection) and absent:
        issues.append("missing_pg")
    invalid = any((issues, extra, changed, refs, stale, protected))
    return Check(
        {
            "document_id": str(doc.id),
            "source": len(source),
            "pg": len(rows),
            "counted": count,
            "recorded": recorded,
            "count_mismatch": count != recorded,
            "kept_empty": kept_empty,
            "missing": absent,
            "extra": extra,
            "different": changed,
            "bad_references": refs,
            "pending": stale,
            "protected": protected,
            "issues": issues,
            "initialized": doc.chunks_initialized,
            "blocked": invalid,
        },
        not invalid,
        not kept_empty and bool(absent or not doc.chunks_initialized),
    )


def write_document(db, spool, doc):
    existing = set(db.scalars(select(Chunk.chunk_id).where(Chunk.document_id == doc.id)))
    inserted = 0
    for key, (data, _) in snapshot_chunks(spool, doc.id).items():
        if key in existing:
            continue
        insert_chunk(db, doc, data, historical=True)
        inserted += 1
        if inserted % 500 == 0:
            db.flush()
    doc.chunks_initialized = True
    db.flush()
    return inserted
