"""按库从 PG 当前修订构建目标索引，目标追平后原子切换查询模型和索引。"""

import logging
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import lazyload

from ..errors.mapping import model_admission_denied
from ..models.owned import Chunk, ChunkCleanup, ChunkIndexBuild, Document, Knowledge
from ..models.owned.chunk_jobs import KNN_FORWARD, KNN_REVERSE, KnnStage
from ..rag.vdb.snapshot import require_complete
from ..rag.vdb.vector_store import collection_name_for_knowledge
from ..repositories.chunks import (
    ChunkData,
    Claim,
    database_now,
    lock_projection_source,
    outstanding,
)
from ..repositories.parser_configuration import knowledge_configuration
from . import chunk_audit as audit
from .chunk_indexing import ProjectionError, _desired_slots
from .chunk_projection_batch import (
    _retire_legacy,
    prepare_operations,
    profiles_for_document,
    write_operations,
)
from .knn_vectors import check_search, compare_units, copied_operations, read_units, validate_units

logger = logging.getLogger(__name__)
WORKER_STAGES = ("pending", "graph_pending", *KNN_FORWARD, *KNN_REVERSE)


def _due():
    now = database_now()
    return (
        ChunkIndexBuild.status.in_(WORKER_STAGES),
        or_(ChunkIndexBuild.next_at.is_(None), ChunkIndexBuild.next_at <= now),
        or_(ChunkIndexBuild.lease_expires_at.is_(None), ChunkIndexBuild.lease_expires_at <= now),
    )


def _claim(runtime):
    with runtime.database.sync_session() as db, db.begin():
        job = db.scalar(
            select(ChunkIndexBuild).where(*_due()).order_by(ChunkIndexBuild.updated_at)
            .limit(1).with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        job.lease_token = uuid.uuid4()
        now = db.scalar(select(database_now()))
        job.lease_expires_at = now + timedelta(seconds=runtime.settings.kb_chunk_es_lease_seconds)
        job.next_at = None
        return (job.knowledge_id, job.lease_token), job.status


def _owned(db, key):
    kb_id, token = key
    return db.scalar(select(ChunkIndexBuild).where(
        ChunkIndexBuild.knowledge_id == kb_id, ChunkIndexBuild.lease_token == token,
        ChunkIndexBuild.status.in_(WORKER_STAGES),
        ChunkIndexBuild.lease_expires_at > database_now(),
    ).with_for_update())


def _release(job, *, wait=False):
    job.lease_token = job.lease_expires_at = None
    job.error_type = None
    job.attempts = 0
    job.next_at = database_now() + timedelta(seconds=2) if wait else None


def _scope(job):
    return select(Chunk).join(Document, Document.id == Chunk.document_id).where(
        Chunk.knowledge_id == job.knowledge_id,
        Document.kb_id == job.knowledge_id,
        Document.chunks_delete_requested_at.is_(None),
    )


def _remaining(job):
    return _scope(job).where(or_(
        Chunk.target_generation.is_distinct_from(job.generation),
        Chunk.target_revision.is_distinct_from(Chunk.revision),
    ))


def _target_count(runtime, index):
    client = runtime.elasticsearch.sync_client()
    if not client.indices.exists(index=index):
        return 0
    response = client.count(index=index, query={
        "bool": {"must_not": [
            {"term": {"projection_deleted": True}},
            {"terms": {"unit_kind": ["text", "image"]}},
        ]}
    })
    require_complete(response, "rebuild_count")
    return response["count"]


def _indexes(job):
    if job.status in KNN_REVERSE:
        return job.target_index, job.source_index
    return job.source_index, job.target_index


def _check_active(kb, job):
    active, _ = _indexes(job)
    if (kb is None or kb.is_folder or kb.status == 2
            or kb.embedding_id != job.source_embedding_id
            or (kb.chunk_index_name or collection_name_for_knowledge(kb.id)) != active
            or knowledge_configuration(kb).index_strategy not in {"rag", "rag_wiki"}):
        raise ProjectionError("重建期间活动配置已改变")
    if job.status != "pending" and (kb.status != 1 or kb.embedding_id != job.target_embedding_id):
        raise ProjectionError("迁移要求知识库启用且模型一致")


def _in_flight(db, job):
    cleanup = select(ChunkCleanup.document_id).where(
        ChunkCleanup.knowledge_id == job.knowledge_id, ChunkCleanup.completed_at.is_(None)
    )
    batches = select(Document.id).where(
        Document.kb_id == job.knowledge_id, Document.active_batch_id.is_not(None)
    )
    pending = _scope(job).where(outstanding())
    return any(db.scalar(select(stmt.exists())) for stmt in (
        _remaining(job), pending, cleanup, batches
    ))


def _switch(runtime, key, count, *, idle_legacy=frozenset()):
    # 投影领取后才读取活动配置。已启动的旧投影保持 outstanding，锁内新启动的
    # 投影要等这次切换提交后才能取得配置。这里不做网络调用。
    with runtime.database.sync_session() as db, db.begin():
        kb = db.get(Knowledge, key[0], with_for_update=True)
        job = _owned(db, key)
        if job is None:
            return
        _check_active(kb, job)
        if _in_flight(db, job):
            _release(job, wait=True)
            return
        if job.status in (*KNN_FORWARD, *KNN_REVERSE):
            reason = audit.processing(
                db, kb.id, require_initialized=True, idle_legacy=idle_legacy,
            )
            if reason in {"incomplete_backfill", "projection_failed"}:
                raise ProjectionError(f"切换前分块未就绪 {reason}")
            if reason:
                _release(job, wait=True)
                return
        logical = _scope(job).where(
            Chunk.deleted.is_(False),
        )
        if db.scalar(select(func.count()).select_from(logical.subquery())) != count:
            raise ProjectionError("目标索引逻辑记录计数不符")
        if job.status == KnnStage.BUILDING:
            job.status = KnnStage.READY
            _release(job, wait=True)
            return
        rebuild_graph = job.status == "pending" and knowledge_configuration(kb).graph_enabled
        kb.embedding_id = job.target_embedding_id
        kb.chunk_index_name = _indexes(job)[1]
        kb.updated_at = database_now()
        job.status = {
            "pending": "graph_pending" if rebuild_graph else "done",
            KnnStage.SWITCHING: KnnStage.WATCHING,
            KnnStage.REVERTING: KnnStage.REVERTED,
        }[job.status]
        if rebuild_graph:
            # 与索引切换一起持久化待派发状态。派发失败或进程中断仍能按租约重试。
            job.attempts = 0
        else:
            _release(job)

    if rebuild_graph:
        _dispatch_graph(runtime, key)


def _dispatch_graph(runtime, key):
    from ..tasks.dispatch import TaskDispatcher

    with runtime.database.sync_session() as db, db.begin():
        job = _owned(db, key)
        if job is None or job.status != "graph_pending":
            return
        kb = db.get(Knowledge, key[0])
        if (
            kb is None or kb.status == 2 or kb.embedding_id != job.target_embedding_id
            or kb.chunk_index_name != job.target_index or not knowledge_configuration(kb).graph_enabled
        ):
            job.status = "done"
            _release(job)
            return
        generation = job.generation

    TaskDispatcher(runtime=runtime).send_sync(
        "app.core.rag.tasks.rebuild_evidence_graph_knowledge",
        args=[str(key[0])], task_id=str(generation),
    )
    with runtime.database.sync_session() as db, db.begin():
        job = _owned(db, key)
        if job is not None and job.generation == generation and job.status == "graph_pending":
            job.status = "done"
            _release(job)


def _rows(db, key, claims, *, reserve=False, profiles=None, copied=None):
    first = claims[0]
    if not lock_projection_source(db, first.knowledge_id, first.document_id):
        return []
    job = _owned(db, key)
    if job is None:
        return []
    by_key = {c.data.chunk_id: c for c in claims}
    rows = db.scalars(select(Chunk).where(
        Chunk.document_id == first.document_id, Chunk.chunk_id.in_(by_key)
    ).order_by(Chunk.chunk_id).with_for_update())
    result = []
    for row in rows:
        claim = by_key[row.chunk_id]
        if row.revision != claim.revision:
            continue
        if reserve:
            slots = (
                _desired_slots(claim, profiles[row.chunk_id])
                if copied is None or claim.data.reference_only
                else set(copied.get(row.chunk_id, {}))
            )
            row.es_issued_slots = sorted(slots | set(row.es_issued_slots))
            claim = replace(claim, issued=tuple(row.es_issued_slots))
        result.append((row, claim))
    return result


def _verify_vectors(runtime, key, job):
    """逐页核对最新 PG 正文、两端向量及检索单元，全量检查在切换事务外执行。"""
    source, target = _indexes(job)
    client = runtime.elasticsearch.sync_client()
    cursor = None
    expected = logical = 0
    while True:
        with runtime.database.sync_session() as db:
            if _owned(db, key) is None:
                raise ProjectionError("向量对账租约失效")
            page = _scope(job).add_columns(Document).options(lazyload("*"))
            if cursor is not None:
                # 分开写出两级游标，避免联表计划把复合行比较下推后重复读取分块。
                doc_id, chunk_id = cursor
                page = page.where(or_(
                    Chunk.document_id > doc_id,
                    and_(Chunk.document_id == doc_id, Chunk.chunk_id > chunk_id),
                ))
            size = min(50, runtime.settings.kb_chunk_es_fetch_size)
            rows = db.execute(page.order_by(Chunk.document_id, Chunk.chunk_id).limit(size)).all()
            if not rows:
                break
            groups = {}
            for row, document in rows:
                claim = Claim(row.document_id, job.knowledge_id, ChunkData.from_row(row),
                              row.revision, key[1], 1, row.deleted, False)
                chunk = claim.data.as_document_chunk(document)
                groups.setdefault(row.document_id, []).append((claim, chunk))
                cursor = row.document_id, row.chunk_id
        for pairs in groups.values():
            claims = [c for c, _ in pairs]
            original = read_units(client, source, claims)
            copied = read_units(client, target, claims)
            for claim, chunk in pairs:
                records = original.get(claim.data.chunk_id, {})
                validate_units(claim, chunk, records)
                compare_units(records, copied.get(claim.data.chunk_id, {}))
                expected += len(records)
                logical += bool(records)
    check_search(client, source, target, indexed=job.status not in KNN_REVERSE, expected=expected)
    return logical


def _finish_build(runtime, key, job):
    if job.status == "pending":
        _switch(runtime, key, _target_count(runtime, job.target_index))
        return
    try:
        count = _verify_vectors(runtime, key, job)
    except ProjectionError:
        # 对账在锁外执行。期间产生的新修订应先补齐，不消耗迁移失败次数。
        with runtime.database.sync_session() as db, db.begin():
            current = _owned(db, key)
            if current is not None and _in_flight(db, current):
                _release(current, wait=True)
                return
        raise
    _switch(runtime, key, count, idle_legacy=audit.idle_legacy_documents(runtime, key[0]))


def _load_vectors(runtime, key, job, claims, profiles):
    client = runtime.elasticsearch.sync_client()
    source, destination = _indexes(job)
    if job.status in KNN_REVERSE and not client.indices.exists(index=destination):
        raise ProjectionError("回退索引缺失，停止反向同步")
    try:
        copied = read_units(client, source, claims)
        for claim in claims:
            chunk_id = claim.data.chunk_id
            profile = profiles[chunk_id]
            if not (claim.deleted or claim.data.reference_only or profile.multimodal):
                raise ProjectionError("迁移期间向量模型类型已改变")
            validate_units(claim, profile.chunk, copied.get(chunk_id, {}))
        return copied
    except ProjectionError:
        with runtime.database.sync_session() as db, db.begin():
            if len(_rows(db, key, claims)) != len(claims):
                if current := _owned(db, key):
                    _release(current, wait=True)
                return None
        raise


def _project_page(runtime, key):
    with runtime.database.sync_session() as db, db.begin():
        job = _owned(db, key)
        if job is None:
            return
        copying = job.status != "pending"
        _, destination = _indexes(job)
        target = job.target_embedding_id, destination
        remaining = _remaining(job)
        _check_active(db.get(Knowledge, job.knowledge_id), job)
        if copying:
            # 只有活动索引已经完成本次修订，原向量才可复用。
            remaining = remaining.where(~outstanding())
        doc_id = db.scalar(remaining.with_only_columns(Chunk.document_id)
                          .order_by(Chunk.document_id).limit(1))
        if doc_id is not None:
            page = remaining.where(Chunk.document_id == doc_id).order_by(Chunk.chunk_id)
            fetch = runtime.settings.kb_chunk_es_fetch_size
            claims = [
                Claim(doc_id, job.knowledge_id, ChunkData.from_row(row), row.revision,
                      job.lease_token, 1, row.deleted, False)
                for row in db.scalars(page.limit(min(50, fetch) if copying else fetch))
            ]
        elif copying:
            if db.scalar(select(_scope(job).where(Chunk.index_status == "failed").exists())):
                raise ProjectionError("活动索引存在失败修订，需先修复对应分块")
            if job.status in (KnnStage.READY, KnnStage.WATCHING) or _in_flight(db, job):
                _release(job, wait=True)
                return
    if doc_id is None:
        _finish_build(runtime, key, job)
        return
    profiles = profiles_for_document(runtime, claims, target=target) if claims else {}
    if not profiles:
        with runtime.database.sync_session() as db, db.begin():
            if job := _owned(db, key):
                _release(job, wait=True)
        return
    copied = None
    if copying:
        copied = _load_vectors(runtime, key, job, claims, profiles)
        if copied is None:
            return
    with runtime.database.sync_session() as db, db.begin():
        claims = [c for _, c in _rows(
            db, key, claims, reserve=True, profiles=profiles, copied=copied
        )]
    if not claims:
        with runtime.database.sync_session() as db, db.begin():
            if job := _owned(db, key):
                _release(job)
        return

    def valid_keys():
        with runtime.database.sync_session() as db:
            return {row.chunk_id for row, _ in _rows(db, key, claims)}

    if copied is None:
        ops, sample = prepare_operations(claims, profiles)
    else:
        ops, sample = copied_operations(claims, profiles, copied)
    errors = write_operations(runtime, profiles[claims[0].data.chunk_id], ops, sample, valid_keys)
    if copying and job.status in KNN_REVERSE:
        # 旧索引可能仍用历史 _id。新修订可见后退役同一逻辑块的历史副本。
        client = runtime.elasticsearch.sync_client()
        _retire_legacy(client, destination, claims[0], valid_keys() - errors.keys(), errors)
    with runtime.database.sync_session() as db, db.begin():
        rows = _rows(db, key, claims)
        job = _owned(db, key)
        if job is None:
            return
        for row, claim in rows:
            if row.chunk_id not in errors:
                row.target_generation = job.generation
                row.target_revision = claim.revision
        if not errors:
            _release(job)
    if errors:
        raise ProjectionError("目标索引有未完成的写入")


def rebuild_once(runtime):
    claim = _claim(runtime)
    if claim is None:
        return False
    key, stage = claim
    try:
        settings = runtime.settings
        interval = min(settings.kb_chunk_es_lease_renew_interval_seconds,
                       settings.kb_chunk_es_lease_seconds / 3)
        with ThreadPoolExecutor(1) as pool:
            work = _dispatch_graph if stage == "graph_pending" else _project_page
            future = pool.submit(work, runtime, key)
            while not wait([future], timeout=interval).done:
                with runtime.database.sync_session() as db, db.begin():
                    job = _owned(db, key)
                    if job is None:
                        break
                    job.lease_expires_at = database_now() + timedelta(
                        seconds=settings.kb_chunk_es_lease_seconds
                    )
            future.result()
    except Exception as exc:
        logger.warning(
            "目标索引构建失败 knowledge_id=%s cause=%s detail=%s",
            key[0], type(exc).__name__, str(exc)[:256] if isinstance(exc, ProjectionError) else "",
        )
        with runtime.database.sync_session() as db, db.begin():
            job = _owned(db, key)
            if job is not None:
                job.attempts += 1
                job.error_type = type(exc).__name__[:128]
                job.lease_token = job.lease_expires_at = None
                if job.status == "graph_pending":
                    job.next_at = database_now() + timedelta(seconds=min(300, 2 ** min(job.attempts, 9)))
                elif (
                    model_admission_denied(exc)
                    or job.attempts >= runtime.settings.kb_chunk_es_max_attempts
                ):
                    if job.status in KNN_REVERSE:
                        job.status = KnnStage.WATCH_FAILED
                    elif job.status in KNN_FORWARD:
                        job.status = KnnStage.FAILED
                    else:
                        job.status = "failed"
                else:
                    job.next_at = database_now() + timedelta(seconds=min(60, 2 ** job.attempts))
    return True
