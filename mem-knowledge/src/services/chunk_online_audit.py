"""逐库扫描物理索引，按文档的稳定版本核对，冲突时只要求变化的文档重新证明。"""

from __future__ import annotations

import sqlite3
import tempfile
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from sqlalchemy import select, text

from ..models.owned import Chunk, ChunkCleanup, ChunkIndexBuild, Document, Knowledge
from ..models.owned.chunk_jobs import KNN_BUSY
from ..rag.vdb.snapshot import require_complete
from ..rag.vdb.vector_store import collection_name_for_knowledge
from ..repositories.chunks import REFERENCE_ONLY, revise
from ..repositories.parser_configuration import knowledge_configuration
from . import chunk_audit as audit
from . import chunk_backfill as bf

_BASELINE_EVENT_TYPES = frozenset(
    {
        "deleted_document_residual",
        "duplicate",
        "duplicate_unit",
        "orphan_child",
        "orphan_child_unit",
        "wrong_library",
        "wrong_library_unit",
        "replaced_file",
        "replaced_file_unit",
        "non_hierarchical",
        "non_hierarchical_unit",
        "standalone_qa",
    }
)
_UNSAFE_EVENT_TYPES = frozenset(
    {
        "invalid_identity",
        "knowledge_mismatch",
        "invalid_chunk",
        "conflicting_duplicate",
        "protected_hierarchy_unit",
        "qa_conflict",
    }
)


def _empty_residual_snapshot():
    return {
        "fingerprint": audit.fingerprint({"residual": [], "events": []}),
        "residual_ids": [],
        "residual_count": 0,
        "standalone_qa_count": 0,
        "total": 0,
        "reasons": {},
    }


def _residual_snapshot(spool, events):
    rows = [
        tuple(row)
        for row in spool.execute(
            """
            SELECT r.doc, r.chunk, r.id, r.reason, s.seq, s.term
            FROM residual r
            LEFT JOIN snapshot s ON s.id = r.id
            ORDER BY r.id
            """
        )
    ]
    baseline_events = [
        dict(event) for event in events if event.get("type") in _BASELINE_EVENT_TYPES
    ]
    baseline_events.sort(
        key=lambda value: (
            value.get("type", ""),
            value.get("document_id", ""),
            value.get("chunk_id", ""),
            value.get("es_id", ""),
        )
    )
    event_ids = [event["es_id"] for event in baseline_events if event.get("es_id")]
    for event in baseline_events:
        event_ids.extend(event.get("units") or [])
    return {
        "fingerprint": audit.fingerprint({"residual": rows, "events": baseline_events}),
        "residual_ids": sorted({row[2] for row in rows} | set(event_ids)),
        "residual_count": len(rows),
        "standalone_qa_count": sum(
            event.get("type") == "standalone_qa" for event in baseline_events
        ),
        "total": len(rows)
        + sum(event.get("type") == "standalone_qa" for event in baseline_events),
        "reasons": dict(Counter(row[3] for row in rows)),
    }


def capture_preexisting_residuals(runtime, kb_id, identity, *, pause=None):
    """Capture historical ES residuals without modifying the index.

    The returned fingerprint is used as a migration baseline. A residual that
    appears, disappears, or changes after plan is treated as a new source
    difference and still blocks verification.
    """
    empty = _empty_residual_snapshot()
    if identity["uuid"] == "absent":
        return empty
    with tempfile.TemporaryDirectory(prefix="kb-residual-baseline-") as folder:
        with closing(sqlite3.connect(Path(folder) / "baseline.sqlite")) as spool:
            bf._prepare_spool(spool)
            events = []
            bf._read_index(
                runtime,
                spool,
                kb_id,
                events.append,
                identity["index"],
                False,
                release=True,
                on_page=lambda _: pause() if pause else None,
            )
            event_types = {event.get("type") for event in events}
            unexpected = event_types & _UNSAFE_EVENT_TYPES
            if (
                unexpected
                or spool.execute("SELECT 1 FROM blocked LIMIT 1").fetchone()
                or spool.execute("SELECT 1 FROM deferred LIMIT 1").fetchone()
            ):
                raise bf.StopLibrary("unclassifiable_preexisting_residual")
            return _residual_snapshot(spool, events)


def index_identity(runtime, kb_id):
    with runtime.database.sync_session() as db:
        kb = db.get(Knowledge, kb_id)
        if not audit.eligible(kb):
            raise bf.StopLibrary("inactive_library")
        name = kb.chunk_index_name or collection_name_for_knowledge(kb.id)
        owner = str(kb.workspace_id)
        strategy = knowledge_configuration(kb).index_strategy
        job = db.get(ChunkIndexBuild, kb_id)
        if job and job.status in ("pending", *KNN_BUSY):
            raise bf.StopLibrary("index_build_busy")
    return {
        "index": name,
        "uuid": bf.index_uuid(runtime.elasticsearch.sync_client(), name) or "absent",
        "workspace": owner,
        "strategy": strategy,
    }


def _versions(db, kb_id):
    # 在一条只读语句内采集文档、分块和回执版本。xmin 只做同库两次读的等值比较，
    # 不当作全局递增序号。摘要不包含正文，不拿写锁。
    return dict(
        db.execute(
            text("""
        SELECT d.id, d.xmin::text || '/' || coalesce(c.facts, '')
        FROM documents d
        LEFT JOIN (
            SELECT document_id, md5(string_agg(
                json_build_array(chunk_id, revision, indexed_revision, index_status,
                                 deleted, xmin::text)::text, ',' ORDER BY chunk_id COLLATE "C"
            )) AS facts FROM chunks WHERE knowledge_id=:kb GROUP BY document_id
        ) c ON c.document_id=d.id
        WHERE d.kb_id=:kb
    """),
            {"kb": kb_id},
        ).all()
    )


def _remaining(db, kb_id):
    checks = (
        (
            "cleanup_pending",
            select(ChunkCleanup.document_id).where(
                ChunkCleanup.knowledge_id == kb_id, ChunkCleanup.completed_at.is_(None)
            ),
        ),
        (
            "failed",
            select(Chunk.chunk_id).where(
                Chunk.knowledge_id == kb_id, Chunk.index_status == "failed"
            ),
        ),
        (
            "unpublished_references",
            select(Chunk.chunk_id).where(
                Chunk.knowledge_id == kb_id,
                ~Chunk.deleted,
                Chunk.chunk_type.in_(REFERENCE_ONLY),
                Chunk.index_status == "not_required",
            ),
        ),
        (
            "unowned_pg_rows",
            select(Chunk.chunk_id).where(
                Chunk.knowledge_id == kb_id,
                ~select(Document.id)
                .where(Document.id == Chunk.document_id, Document.kb_id == kb_id)
                .exists(),
            ),
        ),
    )
    return [name for name, query in checks if db.scalar(select(query.exists()))]


def repair_references(runtime, kb_id, pause, delay):
    """仅重驱旧版本未发往 ES 的引用块，不修改内容、排序和计数。"""
    last = None
    while True:
        pause()
        with runtime.database.sync_session() as db, db.begin():
            kb = db.get(Knowledge, kb_id, with_for_update={"read": True, "nowait": True})
            if not audit.eligible(kb):
                raise bf.StopLibrary("inactive_library")
            query = select(Document.id).where(
                Document.kb_id == kb_id,
                Document.chunks_delete_requested_at.is_(None),
                Document.active_batch_id.is_(None),
                Document.chunks_initialized,
                select(Chunk.chunk_id)
                .where(
                    Chunk.document_id == Document.id,
                    Chunk.knowledge_id == kb_id,
                    Chunk.chunk_type.in_(REFERENCE_ONLY),
                    ~Chunk.deleted,
                    Chunk.index_status == "not_required",
                )
                .exists(),
            )
            if last:
                query = query.where(Document.id >= last)
            last = db.scalar(query.order_by(Document.id).limit(1).with_for_update(skip_locked=True))
            if last is None:
                break
            rows = list(
                db.scalars(
                    select(Chunk)
                    .where(
                        Chunk.document_id == last,
                        Chunk.knowledge_id == kb_id,
                        Chunk.chunk_type.in_(REFERENCE_ONLY),
                        ~Chunk.deleted,
                        Chunk.index_status == "not_required",
                    )
                    .order_by(Chunk.chunk_id)
                    .limit(100)
                    .with_for_update(nowait=True)
                )
            )
            for row in rows:
                revise(row, needs_es=True)
        yield last, len(rows)
        if delay:
            time.sleep(delay)


def _missing_vectors(client, index, ignored_ids=()):
    # 历史零修订 QA 文本可以只有全文索引。沿用 kNN 兼容规则，不以此放过新写或缺图。
    legacy_qa = {
        "bool": {
            "filter": [
                {"term": {"unit_kind": "text"}},
                {"term": {"chunk_type": "qa"}},
            ],
            "must_not": [{"exists": {"field": "content_revision"}}],
        }
    }
    excluded = [
        {"term": {"projection_deleted": True}},
        {"terms": {"chunk_type": sorted(REFERENCE_ONLY)}},
        {"terms": {"metadata.chunk_type": sorted(REFERENCE_ONLY)}},
        {"term": {"unit_kind": "chunk_record"}},
        {"exists": {"field": "vector"}},
        legacy_qa,
    ]
    if ignored_ids:
        excluded.append({"ids": {"values": list(ignored_ids)}})
    result = client.count(index=index, query={"bool": {"must_not": excluded}})
    require_complete(result, "check_live_chunk_vectors")
    return result["count"]


def _compare(runtime, kb_id, identity, spool, todo, pause, emit, baseline):
    index = identity["index"]
    events = []
    bf._prepare_spool(spool)
    if identity["uuid"] != "absent":
        bf._read_index(
            runtime,
            spool,
            kb_id,
            events.append,
            index,
            False,
            release=True,
            on_page=lambda _: pause(),
        )
        if identity["strategy"] in {"rag", "rag_wiki"}:
            missing = _missing_vectors(
                runtime.elasticsearch.sync_client(), index, baseline.get("residual_ids", [])
            )
            if missing:
                emit({"status": "missing_vectors", "count": missing})
                return set(), "missing_vectors"
        event_types = {event.get("type") for event in events}
        if (
            event_types & _UNSAFE_EVENT_TYPES
            or spool.execute("SELECT 1 FROM blocked LIMIT 1").fetchone()
            or spool.execute("SELECT 1 FROM deferred LIMIT 1").fetchone()
        ):
            emit({"status": "source_difference", "events": dict(Counter(
                event.get("type") for event in events if event.get("type")
            ))})
            return set(), "incomplete_source"
        current = _residual_snapshot(spool, events)
        if current["fingerprint"] != baseline.get("fingerprint"):
            emit(
                {
                    "status": "source_difference",
                    "reason": "preexisting_residual_changed",
                    "baseline": baseline.get("total", 0),
                    "current": current["total"],
                }
            )
            return set(), "preexisting_residual_changed"
        if current["total"]:
            emit(
                {
                    "status": "preexisting_residuals",
                    "count": current["total"],
                    "reasons": current["reasons"],
                }
            )
    failures = set()
    for key in todo:
        pause()
        with runtime.database.sync_session() as db:
            doc = db.get(Document, key)
            if doc is None or doc.kb_id != kb_id:
                failures.add(key)
                continue
            checked = audit.inspect_document(
                db,
                spool,
                doc,
                projection=True,
                verify=True,
                legacy_index=False,
                confirm_empty=False,
            )
            details = checked.details
        if not checked.valid:
            failures.add(key)
        if not checked.valid or details["count_mismatch"]:
            emit(
                {
                    "status": "difference" if not checked.valid else "historical_count",
                    **{k: v[:20] if isinstance(v, list) else v for k, v in details.items()},
                }
            )
    return failures, None


def verify_library(
    runtime, kb_id, identity, *, pause, emit, attempts, delay, preexisting_residuals=None
):
    baseline = preexisting_residuals or _empty_residual_snapshot()
    with runtime.database.sync_session() as db:
        targets = _versions(db, kb_id)
    watermark = audit.fingerprint(sorted((str(key), token) for key, token in targets.items()))
    todo = set(targets)
    passed = {}
    issues = []
    for attempt in range(attempts):
        pause()
        if index_identity(runtime, kb_id) != identity:
            raise bf.StopLibrary("index_changed")
        with runtime.database.sync_session() as db:
            before = _versions(db, kb_id)
        # 其他文档重试期间，已通过的文档也可能产生新的修订或被删除。
        for doc in list(passed):
            if passed[doc] != before.get(doc):
                del passed[doc]
                todo.add(doc)
        todo |= before.keys() - passed.keys()
        with tempfile.TemporaryDirectory(prefix="kb-verify-") as folder:
            with closing(sqlite3.connect(Path(folder) / "check.sqlite")) as spool:
                failed, source_error = _compare(
                    runtime,
                    kb_id,
                    identity,
                    spool,
                    todo & before.keys(),
                    pause,
                    emit,
                    baseline,
                )
        if index_identity(runtime, kb_id) != identity:
            raise bf.StopLibrary("index_changed")
        with runtime.database.sync_session() as db:
            after = _versions(db, kb_id)
            issues = _remaining(db, kb_id)
        if source_error:
            issues.append(source_error)
        else:
            # 删文档后只有全库扫描确认 ES 不再有残留且清理已完成，才确认已撤下。
            passed.update(
                {doc: after.get(doc) for doc in todo - failed if before.get(doc) == after.get(doc)}
            )
            for doc in list(passed):
                if passed[doc] != after.get(doc):
                    del passed[doc]
                    todo.add(doc)
            todo = (todo | set(after)) - passed.keys()
        emit(
            {
                "status": "checkpoint",
                "pass": attempt + 1,
                "watermark": watermark,
                "target_count": len(targets),
                "checked": len(passed),
                "pending": len(todo),
                "issues": issues,
                "sample": sorted(map(str, todo))[:20],
                "preexisting_residuals": baseline.get("total", 0),
            }
        )
        if not issues and not todo:
            return True
        if attempt + 1 < attempts:
            time.sleep(delay)
    return False
