"""ES 存量接管与增量写入共享的文档边界。只补缺，不删除或覆盖历史来源。"""

from __future__ import annotations

import logging
import sqlite3
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from elasticsearch import ApiError, TransportError
from redis.exceptions import RedisError
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import lazyload

from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..models.owned import Chunk, ChunkIndexBuild, Document, Knowledge
from ..models.owned.chunk_jobs import KNN_BUSY
from ..rag.retrieval.elasticsearch_queries import build_chunk_record_filter
from ..rag.vdb.snapshot import require_complete
from ..rag.vdb.vector_store import collection_name_for_knowledge
from ..repositories.chunks import ChunkData, InvalidChunk, chunk_values, integer_field
from ..tasks.state import get_parse_task
from . import chunk_audit as audit
from . import chunk_backfill as bf

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Result:
    status: str
    count: int = 0
    reason: str = ""
    max_page_ms: float = 0.0


@dataclass(frozen=True)
class Baseline:
    kb_id: uuid.UUID
    doc_id: uuid.UUID
    index: str
    file_id: uuid.UUID
    stamp: str
    recorded: int
    run: int
    progress: float


def _scope(db, kb_id, doc_id, *, lock=False, pickup=False, interactive=False):
    # 库共享锁只保护归属及代次，回填不等待用户已有的锁。
    options = {"read": True, "nowait": not interactive} if lock else None
    kb = db.get(Knowledge, kb_id, with_for_update=options)
    if not audit.eligible(kb):
        return Result("withdrawn", reason="inactive_library")
    stmt = (
        select(Document)
        .options(lazyload("*"))
        .where(Document.id == doc_id, Document.kb_id == kb_id)
    )
    doc = db.scalar(stmt.with_for_update(nowait=not interactive) if lock else stmt)
    if doc is None or doc.chunks_delete_requested_at:
        return Result("withdrawn", reason="document_removed")
    if doc.chunks_initialized:
        return Result("current")
    if not interactive and (
        doc.active_batch_id
        or doc.last_completed_batch_id
        or doc.pending_handoffs
        or (not pickup and doc.run == 1)
    ):
        return Result("busy", reason="document_batch")
    if doc.configuration is None:
        return Result("review", reason="missing_configuration")
    job = db.get(ChunkIndexBuild, kb_id)
    if job and job.status in ("pending", *KNN_BUSY):
        return Result("busy", reason="index_build")
    index = kb.chunk_index_name or collection_name_for_knowledge(kb_id)
    # 局部编辑不会改变文档代次。保留它的修订即可，无需因计数变化回滚其他页。
    stamp = audit.fingerprint(
        (
            kb.embedding_id,
            index,
            doc.file_id,
            doc.status,
            doc.run,
            doc.configuration.chunk_method,
            doc.last_completed_batch_id,
            job.generation if job else None,
        )
    )
    return doc, Baseline(
        kb_id, doc_id, index, doc.file_id, stamp, doc.chunk_num or 0, doc.run, doc.progress
    )


def _baseline(runtime, kb, doc_id, *, pickup=False, interactive=False):
    with runtime.database.sync_session() as db:
        state = _scope(db, kb, doc_id, pickup=pickup, interactive=interactive)
        return state if isinstance(state, Result) else state[1]


def _lock(db, base, *, pickup, interactive=False):
    db.execute(
        text("SET LOCAL lock_timeout = '1s'" if interactive else "SET LOCAL lock_timeout = '100ms'")
    )
    state = _scope(db, base.kb_id, base.doc_id, lock=True, pickup=pickup, interactive=interactive)
    if isinstance(state, Result):
        return state
    doc, current = state
    if current.stamp != base.stamp:
        return Result("busy", reason="document_changed")
    return doc


def _write_page(runtime, base, values, *, pickup=False, interactive=False):
    """每一页独立提交。唯一键覆盖增量和墓碑，任何冲突均不更新原行。"""
    with runtime.database.sync_session() as db, db.begin():
        doc = _lock(db, base, pickup=pickup, interactive=interactive)
        if isinstance(doc, Result):
            return doc
        stmt = (
            insert(Chunk.__table__)
            .on_conflict_do_nothing(index_elements=[Chunk.document_id, Chunk.chunk_id])
            .returning(Chunk.chunk_id)
        )
        return len(db.scalars(stmt, [chunk_values(doc, v, historical=True) for v in values]).all())


def _pages(spool, doc_id, limit):
    # 依赖先行，批量限制同时考虑行数和正文体积。
    for references in (True, False):
        group, size = [], 0
        for _, data, _ in audit.snapshot_chunks(spool, doc_id):
            if data.reference_only != references:
                continue
            length = len(bf._payload(data))
            if group and (len(group) >= limit or size + length > 1024 * 1024):
                yield group
                group, size = [], 0
            group.append(data)
            size += length
        if group:
            yield group


def read_snapshot(runtime, base, spool, *, on_page=None):
    """只读一篇文档的当前索引。对历史异常留存证据，不运行冻结模式的清理。"""
    client = runtime.elasticsearch.sync_client()
    index_id = bf.index_uuid(client, base.index)
    bf._prepare_spool(spool)
    if not index_id:
        return Result("review", reason="missing_index") if base.recorded else None
    events = set()
    valid = bf._read_index(
        runtime,
        spool,
        base.kb_id,
        lambda event: events.add(event["type"]),
        base.index,
        False,
        release=True,
        document_id=base.doc_id,
        on_page=on_page,
    )
    if not valid:
        return Result("review", reason="invalid_source")
    if spool.execute("SELECT 1 FROM deferred LIMIT 1").fetchone():
        return Result("review", reason="qa_conflict")
    if spool.execute("SELECT 1 FROM residual LIMIT 1").fetchone() or "standalone_qa" in events:
        return Result("review", reason="source_repair_required")
    if bf.index_uuid(client, base.index) != index_id:
        return Result("busy", reason="index_changed")
    return index_id


def _check_source(runtime, base, spool, *, pickup):
    # 首次接管前校验引用和归属。已经有更新修订的块只由增量链路处理。
    invalid = spool.execute("""
        SELECT 1 FROM logical l WHERE
        (json_extract(payload, '$.chunk_type')='child' AND NOT EXISTS (
            SELECT 1 FROM logical p WHERE p.doc=l.doc
            AND p.chunk=json_extract(l.payload, '$.parent_id')
            AND json_extract(p.payload, '$.chunk_type')='parent'))
        OR (json_extract(payload, '$.source_chunk_id') IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM logical p WHERE p.doc=l.doc
            AND p.chunk=json_extract(l.payload, '$.source_chunk_id')
            AND json_extract(p.payload, '$.chunk_type')='source'))
        LIMIT 1
    """).fetchone()
    if invalid:
        return Result("review", reason="broken_relation")
    count = spool.execute("SELECT count(*) FROM logical").fetchone()[0]
    if not count:
        if base.recorded:
            return Result("review", reason="missing_source")
        if not pickup and (base.run or base.progress != 1):
            return Result("preserved", reason="unprocessed_empty")
    # 每次续跑都以已提交的 PG 行为准，不信任进程上次写日志的时点。
    spool.execute("CREATE TEMP TABLE present (chunk TEXT PRIMARY KEY)")
    # 新格式记录必须有 PG 来源，否则可能是克隆错库或待清理的另一代索引。
    with runtime.database.sync_session() as db:
        for key, incoming, rev, row in audit._paired_chunks(db, spool, base.doc_id):
            if row is None:
                if (
                    rev
                    or spool.execute(
                        "SELECT 1 FROM logical WHERE doc=? AND chunk=? AND es_id GLOB 'pg1:[up]:*'",
                        (str(base.doc_id), key),
                    ).fetchone()
                ):
                    return Result("review", reason="managed_source_without_pg")
                continue
            if row.knowledge_id != base.kb_id:
                return Result("review", reason="wrong_library")
            if not row.deleted and row.revision == 0 and row.index_status == "done":
                if incoming is None or ChunkData.from_row(row) != incoming:
                    return Result("busy", reason="baseline_changed")
            spool.execute("INSERT INTO present VALUES (?)", (key,))
    # 只裁剪本次临时快照。提交前的并发新增仍由 PG 唯一键保护。
    spool.execute("DELETE FROM logical WHERE chunk IN (SELECT chunk FROM present)")
    return None


def initialize(
    runtime: ProcessRuntime,
    kb_id: uuid.UUID,
    doc_id: uuid.UUID,
    *,
    dry_run=False,
    pickup=False,
    limit=100,
    pause: Callable[[], None] | None = None,
    delay=0.0,
    expected_index_id: str | None = None,
    on_commit: Callable[[int, float], None] | None = None,
) -> Result:
    written, longest = 0, 0.0
    try:
        base = _baseline(runtime, kb_id, doc_id, pickup=pickup)
        if isinstance(base, Result):
            return base
        if not pickup and get_parse_task(runtime.redis.sync_client(), doc_id):
            return Result("busy", reason="parse_active")
        client = runtime.elasticsearch.sync_client()
        with tempfile.TemporaryDirectory(prefix="kb-online-") as folder:
            spool = sqlite3.connect(Path(folder) / "doc.sqlite")
            try:
                index_id = read_snapshot(
                    runtime,
                    base,
                    spool,
                    on_page=(lambda _: pause()) if pause else None,
                )
                if isinstance(index_id, Result):
                    return index_id
                if expected_index_id and (index_id or "absent") != expected_index_id:
                    return Result("review", reason="source_replaced")
                if issue := _check_source(runtime, base, spool, pickup=pickup):
                    return issue
                if dry_run:
                    return Result(
                        "planned", spool.execute("SELECT count(*) FROM logical").fetchone()[0]
                    )
                checked_at = time.monotonic()
                for page in _pages(spool, doc_id, limit):
                    if pause:
                        pause()
                    # 防止长时间任务在索引同名重建后继续发布旧快照。
                    if time.monotonic() - checked_at >= 1:
                        if bf.index_uuid(client, base.index) != index_id:
                            return Result("busy", written, "index_changed", longest)
                        checked_at = time.monotonic()
                    for attempt in range(3):
                        try:
                            started = time.monotonic()
                            result = _write_page(runtime, base, page, pickup=pickup)
                            break
                        except OperationalError as exc:
                            if getattr(exc.orig, "sqlstate", None) != "55P03" or attempt == 2:
                                raise
                            # 已退出事务，优先让正在编辑的用户提交，短暂冲突无需重新抓整篇。
                            time.sleep(0.025 * (attempt + 1))
                    page_ms = round(1000 * (time.monotonic() - started), 2)
                    longest = max(longest, page_ms)
                    if isinstance(result, Result):
                        return Result(result.status, written, result.reason, longest)
                    written += result
                    # 已经退出 PG 写事务，暂停、进度落盘与限速均不再占用文档锁。
                    if on_commit:
                        on_commit(result, page_ms)
                    if delay:
                        time.sleep(delay)
                if pause:
                    pause()
                if bf.index_uuid(client, base.index) != index_id:
                    return Result("busy", written, "index_changed", longest)
                with runtime.database.sync_session() as db, db.begin():
                    doc = _lock(db, base, pickup=pickup)
                    if isinstance(doc, Result):
                        return Result(doc.status, written, doc.reason, longest)
                    doc.chunks_initialized = True
                return Result("migrated", written, max_page_ms=longest)
            finally:
                spool.close()
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) not in {"55P03", "40P01", "40001"}:
            raise
        return Result("busy", written, "lock_busy", longest)
    except (InvalidChunk, bf.StopLibrary) as exc:
        return Result("review", written, str(exc), longest)


def _query(base):
    return {
        "filter": [
            {"term": {"metadata.document_id": str(base.doc_id)}},
            {"term": {"metadata.knowledge_id": str(base.kb_id)}},
            build_chunk_record_filter(),
        ],
        "must_not": [{"term": {"projection_deleted": True}}],
    }


def _fetch(client, base, *, keys=None, dependants=None, last=False):
    query = _query(base)
    if keys or dependants:
        fields = (
            ("metadata.doc_id", "chunk_id")
            if keys
            else ("metadata.parent_id", "parent_id", "metadata.source_chunk_id", "source_chunk_id")
        )
        query["filter"].append(
            {
                "bool": {
                    "should": [{"terms": {key: sorted(keys or dependants)}} for key in fields],
                    "minimum_should_match": 1,
                }
            }
        )
    result = client.search(
        index=base.index,
        query={"bool": query},
        size=1 if last or dependants else 100,
        track_total_hits=True,
        version=True,
        allow_partial_search_results=False,
        sort=[{"metadata.sort_id": {"order": "desc", "unmapped_type": "long"}}] if last else None,
        source_excludes=["vector"],
    )
    require_complete(result, "load_legacy_chunk")
    hits = result["hits"]["hits"]
    if keys and result["hits"]["total"]["value"] != len(hits):
        raise InvalidChunk("ambiguous_chunk")
    return hits


def _lookup(client, base, keys):
    by_key = {}
    for hit in _fetch(client, base, keys=keys):
        source = hit["_source"]
        meta = source["metadata"]
        key = bf._source_key(source, meta)
        if (
            key not in keys
            or meta.get("file_id") not in (None, str(base.file_id))
            or meta.get("document_id") != str(base.doc_id)
            or meta.get("knowledge_id") != str(base.kb_id)
        ):
            raise InvalidChunk("binding_changed")
        if hit["_id"].startswith(("pg1:p:", "pg1:u:")) or source.get("content_revision"):
            # 新写入已经有 PG 行，不能从它的检索副本反向创建基线。
            continue
        if bf._edited_qa(source, meta, hit.get("_version"), 0):
            meta = dict(meta, question=source["question"], answer=source["answer"])
        data = bf._fixed_fields(source, meta, key)
        if key in by_key and data != by_key[key]:
            raise InvalidChunk("conflicting_duplicate")
        by_key[key] = data
    return by_key


def prepare_edit(runtime, kb_id, doc_id, *, key, parents, append, deleting):
    """局部写只预取相关块，避免一条编辑同步等待整篇文档。"""
    base = _baseline(runtime, kb_id, doc_id, interactive=True)
    if isinstance(base, Result):
        if base.status == "current":
            return 0
        if base.status == "withdrawn":
            raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
        raise KnowledgeError.from_code("KB_CONFLICT")
    try:
        client = runtime.elasticsearch.sync_client()
        if not client.indices.exists(index=base.index):
            if base.recorded:
                raise InvalidChunk("missing_source")
            return 0
        last = _fetch(client, base, last=True) if append else []
        high = (
            integer_field(last[0]["_source"]["metadata"].get("sort_id", 0), "sort_id")
            if last
            else 0
        )
        keys = {key} if key else parents
        if not keys:
            return high
        rows = _lookup(client, base, keys)
        refs = {
            v.parent_id or v.source_chunk_id
            for v in rows.values()
            if v.parent_id or v.source_chunk_id
        }
        if refs:
            rows.update(_lookup(client, base, refs))
        if deleting and _fetch(client, base, dependants={key}):
            raise KnowledgeError.from_code("KB_CONFLICT", diagnostic="dependent chunks still exist")
        if rows:
            result = _write_page(
                runtime,
                base,
                sorted(rows.values(), key=lambda v: not v.reference_only),
                interactive=True,
            )
            if isinstance(result, Result) and result.status != "current":
                raise KnowledgeError.from_code("KB_CONFLICT")
        return high
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) not in {"55P03", "40P01", "40001"}:
            raise
        raise KnowledgeError.from_code("KB_CONFLICT") from exc
    except InvalidChunk as exc:
        raise KnowledgeError.from_code("KB_CONFLICT") from exc
    except (ApiError, TransportError, RuntimeError) as exc:
        raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE", http_status_override=503) from exc


def before_batch(runtime, doc_id, *, pickup=False):
    """整篇替换、QA 追加和启停需要完整旧集合。已接管和新建文档不再读 ES。"""
    with runtime.database.sync_session() as db:
        kb = db.scalar(
            select(Document.kb_id).where(
                Document.id == doc_id,
                Document.chunks_initialized.is_(False),
                Document.chunks_delete_requested_at.is_(None),
                Document.active_batch_id.is_(None),
            )
        )
    if kb is None:
        return
    try:
        for wait in (0, 0.03, 0.1):
            if wait:
                time.sleep(wait)
            result = initialize(runtime, kb, doc_id, pickup=pickup)
            if result.status in {"current", "migrated"}:
                return
            if result.status == "withdrawn":
                raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
            if result.status != "busy":
                break
    except (ApiError, TransportError, RedisError, OSError, RuntimeError) as exc:
        logger.warning("历史分块读取失败 document_id=%s type=%s", doc_id, type(exc).__name__)
        raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE", http_status_override=503) from exc
    raise KnowledgeError.from_code("KB_CONFLICT", diagnostic=f"legacy {result.reason}")
