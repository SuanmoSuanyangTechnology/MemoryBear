"""独立的分块索引 Worker。通过持久租约处理 PostgreSQL 待索引行。"""

from __future__ import annotations

import argparse
import logging
import signal
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from itertools import batched
from pathlib import Path
from threading import Event

from sqlalchemy import func, select

from ..application.runtime import ProcessRuntime, get_worker_runtime
from ..models.owned import Chunk, Document
from ..processing.links import index_links, index_observation
from ..repositories.chunks import claim_chunks, outstanding, renew_lease
from ..services.chunk_indexing import acknowledge, project_claim, record_failure
from ..services.chunk_projection_batch import project_group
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
        record_failure(runtime, claim, exc)
        return None
    acknowledge(runtime, claim, None)


def _index_group(runtime, claims, links=None):
    with index_observation(links or {}, claims):
        return _project_group(runtime, claims)


def _project_group(runtime, claims):
    if len(claims) == 1:
        return _index_one(runtime, claims[0])
    try:
        return project_group(runtime, claims)
    except Exception as exc:
        # 单项无法向量化时逐个定位，其他块仍能完成。不重复递增领取次数。
        logger.warning("分批索引转逐项核对 size=%s cause=%s", len(claims), type(exc).__name__)
        for claim in claims:
            _index_one(runtime, claim)


def _worker_count(runtime: ProcessRuntime) -> int:
    return min(10, runtime.settings.kb_chunk_es_fetch_size)


def index_once(runtime: ProcessRuntime, pool: ThreadPoolExecutor) -> int:
    settings = runtime.settings
    batch_size = settings.embedding_batch_size
    with runtime.database.sync_session() as db, db.begin():
        claims = claim_chunks(
            db,
            _worker_count(runtime) * batch_size,
            settings.kb_chunk_es_lease_seconds,
            settings.kb_chunk_es_max_attempts,
        )
    links = index_links(runtime, claims)
    groups = defaultdict(list)
    for claim in claims:
        # 撤下无需模型。末次租约结果未知时必须逐条核验，不能再次写入。
        kind = claim.token if claim.recovery_only else claim.deleted or claim.data.reference_only
        groups[(claim.document_id, kind)].append(claim)
    pending = {
        pool.submit(_index_group, runtime, batch, links): batch
        for group in groups.values()
        for batch in batched(group, batch_size)
    }
    renewal = min(
        settings.kb_chunk_es_lease_renew_interval_seconds, settings.kb_chunk_es_lease_seconds / 3
    )
    while pending:
        done, running = wait(pending, timeout=renewal)
        for future in done:
            pending.pop(future)
            future.result()
        if running:
            with runtime.database.sync_session() as db, db.begin():
                for future in running:
                    for claim in pending[future]:
                        renew_lease(db, claim, settings.kb_chunk_es_lease_seconds)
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


def _background(runtime, stop, action, interval):
    while not stop.is_set():
        try:
            if action(runtime):
                continue
        except Exception:
            logger.exception("分块后台任务失败 action=%s", action.__name__)
        stop.wait(interval)


def run_worker(runtime: ProcessRuntime, stop: Event) -> None:
    from ..services.chunk_document_deletion import resume_deletions
    from ..services.chunk_handoffs import resume_handoffs
    from ..services.chunk_rebuild import rebuild_once
    from ..services.document_status import resume_status_repairs
    from ..services.file_cleanup import resume_file_deletions

    path = Path(runtime.settings.kb_worker_health_state_file)
    state = build_worker_state(role=ROLE, queues={"chunks"}, phase=WorkerPhase.STARTING)
    write_worker_state(path, state)
    next_report = 0.0
    try:
        _check_dependencies(runtime)
        transition_worker_state(path, WorkerPhase.READY)
        workers = _worker_count(runtime)
        background = (
            resume_handoffs, resume_deletions, resume_file_deletions, rebuild_once,
            resume_status_repairs,
        )
        with (
            ThreadPoolExecutor(max_workers=workers) as pool,
            ThreadPoolExecutor(len(background)) as jobs,
        ):
            for action in background:
                jobs.submit(_background, runtime, stop, action, HANDOFF_SCAN_SECONDS)
            while not stop.is_set():
                try:
                    found = index_once(runtime, pool)
                    now = time.monotonic()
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
