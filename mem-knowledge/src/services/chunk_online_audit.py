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


def _missing_vectors(client, index):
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
    result = client.count(
        index=index,
        query={
            "bool": {
                "must_not": [
                    {"term": {"projection_deleted": True}},
                    {"terms": {"chunk_type": sorted(REFERENCE_ONLY)}},
                    {"terms": {"metadata.chunk_type": sorted(REFERENCE_ONLY)}},
                    {"term": {"unit_kind": "chunk_record"}},
                    {"exists": {"field": "vector"}},
                    legacy_qa,
                ]
            }
        },
    )
    require_complete(result, "check_live_chunk_vectors")
    return result["count"]


def _compare(runtime, kb_id, identity, spool, todo, pause, emit):
    index = identity["index"]
    events = Counter()
    bf._prepare_spool(spool)
    if identity["uuid"] != "absent":
        valid = bf._read_index(
            runtime,
            spool,
            kb_id,
            lambda e: events.update([e["type"]]),
            index,
            False,
            release=True,
            on_page=lambda _: pause(),
        )
        if identity["strategy"] in {"rag", "rag_wiki"}:
            missing = _missing_vectors(runtime.elasticsearch.sync_client(), index)
            if missing:
                emit({"status": "missing_vectors", "count": missing})
                return set(), "missing_vectors"
        if (
            not valid
            or events["standalone_qa"]
            or spool.execute("SELECT 1 FROM deferred LIMIT 1").fetchone()
            or spool.execute("SELECT 1 FROM residual LIMIT 1").fetchone()
        ):
            emit({"status": "source_difference", "events": dict(events)})
            return set(), "incomplete_source"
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


def verify_library(runtime, kb_id, identity, *, pause, emit, attempts, delay):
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
            }
        )
        if not issues and not todo:
            return True
        if attempt + 1 < attempts:
            time.sleep(delay)
    return False
