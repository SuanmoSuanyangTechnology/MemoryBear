"""独立的分块索引 Worker。通过持久租约处理 PostgreSQL 待索引行。"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from threading import Event

from sqlalchemy import func, select

from ..application.runtime import ProcessRuntime, get_worker_runtime
from ..errors import KnowledgeError
from ..models.owned import Chunk, Document
from ..repositories.chunks import claim_chunks, outstanding, renew_lease
from ..services.chunk_indexing import ProjectionError, acknowledge, project_claim
from .worker_health import (
    WorkerPhase,
    build_worker_state,
    evaluate_probe,
    remove_worker_state_if_owned,
    transition_worker_state,
    write_worker_state,
)

logger = logging.getLogger(__name__)
ROLE = "chunk_indexer"
HANDOFF_SCAN_SECONDS = 5
METRICS_INTERVAL_SECONDS = 60


def _index_one(runtime, claim):
    try:
        if not project_claim(runtime, claim):
            return None
    except Exception as exc:
        detail = str(exc) if isinstance(exc, ProjectionError) else type(exc).__name__
        logger.error(
            "分块索引失败 document_id=%s chunk_id=%s revision=%s attempt=%s cause=%s",
            claim.document_id,
            claim.data.chunk_id,
            claim.revision,
            claim.attempts,
            detail,
        )
        invalid_length = (
            isinstance(exc, KnowledgeError) and exc.code == "KB_CHUNK_MODEL_INPUT_RANGE"
        )
        if invalid_length:
            detail = json.dumps({"code": exc.code, "params": dict(exc.params)})
        acknowledge(runtime, claim, detail, terminal=invalid_length)
        return None
    if acknowledge(runtime, claim, None):
        return claim.knowledge_id, claim.document_id
    return None


def index_once(runtime: ProcessRuntime, pool: ThreadPoolExecutor) -> int:
    settings = runtime.settings
    with runtime.database.sync_session() as db, db.begin():
        claims = claim_chunks(
            db,
            settings.kb_chunk_es_fetch_size,
            settings.kb_chunk_es_lease_seconds,
            settings.kb_chunk_es_max_attempts,
        )
    pending = {pool.submit(_index_one, runtime, claim): claim for claim in claims}
    graph_documents = set()
    renewal = min(
        settings.kb_chunk_es_lease_renew_interval_seconds, settings.kb_chunk_es_lease_seconds / 3
    )
    while pending:
        done, running = wait(pending, timeout=renewal)
        for future in done:
            pending.pop(future)
            if result := future.result():
                graph_documents.add(result)
        if running:
            with runtime.database.sync_session() as db, db.begin():
                for future in running:
                    renew_lease(db, pending[future], settings.kb_chunk_es_lease_seconds)
    if graph_documents:
        from ..services.chunk_handoffs import dispatch_manual_graph

        for knowledge_id, document_id in graph_documents:
            dispatch_manual_graph(runtime, knowledge_id, document_id)
    return len(claims)


def _report(runtime: ProcessRuntime) -> None:
    with runtime.database.sync_session() as db:
        index_stats = db.execute(
            select(
                Chunk.index_status,
                func.count(),
                func.min(Chunk.updated_at),
            )
            .where(outstanding())
            .group_by(Chunk.index_status)
        ).all()
        handoffs = db.scalar(
            select(func.count())
            .select_from(Document)
            .where(func.cardinality(Document.pending_handoffs) > 0)
        )
    logger.info(
        "分块索引状态 backlog=%s pending_handoffs=%s",
        {status: {"count": count, "oldest": str(oldest)} for status, count, oldest in index_stats},
        handoffs,
    )


def _check_dependencies(runtime: ProcessRuntime) -> None:
    with runtime.database.sync_session() as db:
        db.execute(select(Chunk.chunk_id).limit(0))
    if not runtime.elasticsearch.sync_client().ping():
        raise RuntimeError("ES 未就绪")


def run_worker(runtime: ProcessRuntime, stop: Event) -> None:
    from ..services.chunk_document_deletion import resume_deletions
    from ..services.chunk_handoffs import resume_handoffs

    path = Path(runtime.settings.kb_worker_health_state_file)
    state = build_worker_state(role=ROLE, queues={"chunks"}, phase=WorkerPhase.STARTING)
    write_worker_state(path, state)
    next_handoffs = next_report = 0.0
    try:
        _check_dependencies(runtime)
        transition_worker_state(path, WorkerPhase.READY)
        with ThreadPoolExecutor(max_workers=runtime.settings.kb_chunk_es_fetch_size) as pool:
            while not stop.is_set():
                try:
                    found = index_once(runtime, pool)
                    now = time.monotonic()
                    if now >= next_handoffs:
                        resume_handoffs(runtime)
                        resume_deletions(runtime)
                        next_handoffs = now + HANDOFF_SCAN_SECONDS
                    if now >= next_report:
                        _report(runtime)
                        next_report = now + METRICS_INTERVAL_SECONDS
                    if not found:
                        stop.wait(runtime.settings.kb_chunk_es_scan_interval_seconds)
                except Exception:
                    logger.exception("分块索引轮询失败")
                    stop.wait(runtime.settings.kb_chunk_es_scan_interval_seconds)
    finally:
        remove_worker_state_if_owned(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", choices=("startup", "live", "ready"))
    args = parser.parse_args()
    runtime = get_worker_runtime()
    if args.check:
        outcome = evaluate_probe(
            args.check,
            state_file=Path(runtime.settings.kb_worker_health_state_file),
            expected_role=ROLE,
        )
        return int(not outcome.ok)
    logging.basicConfig(level=runtime.settings.kb_log_level)
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        run_worker(runtime, stop)
    finally:
        runtime.close_sync()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
