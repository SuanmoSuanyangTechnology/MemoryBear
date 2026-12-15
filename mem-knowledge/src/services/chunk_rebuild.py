"""按库从 PG 当前修订构建目标索引，目标追平后原子切换查询模型和索引。"""

import logging
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import timedelta

from sqlalchemy import func, or_, select

from ..models.owned import Chunk, ChunkCleanup, ChunkIndexBuild, Document, Knowledge
from ..rag.vdb.snapshot import require_complete
from ..rag.vdb.vector_store import collection_name_for_knowledge
from ..repositories.chunks import (
    PG_ONLY,
    ChunkData,
    Claim,
    database_now,
    lock_projection_source,
    outstanding,
)
from ..repositories.parser_configuration import knowledge_configuration
from .chunk_indexing import ProjectionError, _desired_slots
from .chunk_projection_batch import prepare_operations, profiles_for_document, write_operations

logger = logging.getLogger(__name__)


def _due():
    now = database_now()
    return (
        ChunkIndexBuild.status == "pending",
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
        return job.knowledge_id, job.lease_token


def _owned(db, key):
    kb_id, token = key
    return db.scalar(select(ChunkIndexBuild).where(
        ChunkIndexBuild.knowledge_id == kb_id, ChunkIndexBuild.lease_token == token,
        ChunkIndexBuild.status == "pending", ChunkIndexBuild.lease_expires_at > database_now(),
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


def _switch(runtime, key, count):
    # 投影领取后才读取活动配置。已启动的旧投影保持 outstanding，锁内新启动的
    # 投影要等这次切换提交后才能取得配置。这里不做网络调用。
    with runtime.database.sync_session() as db, db.begin():
        kb = db.get(Knowledge, key[0], with_for_update=True)
        job = _owned(db, key)
        if job is None:
            return
        if (kb is None or kb.status == 2 or kb.embedding_id != job.source_embedding_id
                or (kb.chunk_index_name or collection_name_for_knowledge(kb.id)) != job.source_index
                or knowledge_configuration(kb).index_strategy not in {"rag", "rag_wiki"}):
            raise ProjectionError("重建期间活动配置已改变")
        pending = _scope(job).where(outstanding())
        cleanup = select(ChunkCleanup.document_id).where(
            ChunkCleanup.knowledge_id == kb.id, ChunkCleanup.completed_at.is_(None)
        )
        batches = select(Document.id).where(
            Document.kb_id == kb.id, Document.active_batch_id.is_not(None)
        )
        if any(db.scalar(select(stmt.exists())) for stmt in (
            _remaining(job), pending, cleanup, batches
        )):
            _release(job, wait=True)
            return
        logical = _scope(job).where(
            Chunk.deleted.is_(False),
            or_(Chunk.chunk_type.is_(None), Chunk.chunk_type.not_in(PG_ONLY)),
        )
        if db.scalar(select(func.count()).select_from(logical.subquery())) != count:
            raise ProjectionError("目标索引逻辑记录计数不符")
        kb.embedding_id = job.target_embedding_id
        kb.chunk_index_name = job.target_index
        kb.updated_at = database_now()
        job.status = "done"
        _release(job)


def _rows(db, key, claims, *, reserve=False, profiles=None):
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
            slots = _desired_slots(claim, profiles[row.chunk_id])
            row.es_issued_slots = sorted(slots | set(row.es_issued_slots))
            claim = replace(claim, issued=tuple(row.es_issued_slots))
        result.append((row, claim))
    return result


def _project_page(runtime, key):
    with runtime.database.sync_session() as db, db.begin():
        job = _owned(db, key)
        if job is None:
            return
        target = job.target_embedding_id, job.target_index
        doc_id = db.scalar(_remaining(job).with_only_columns(Chunk.document_id)
                           .order_by(Chunk.document_id).limit(1))
        if doc_id is not None:
            page = _remaining(job).where(Chunk.document_id == doc_id).order_by(Chunk.chunk_id)
            claims = [
                Claim(doc_id, job.knowledge_id, ChunkData.from_row(row), row.revision,
                      job.lease_token, 1, row.deleted, False)
                for row in db.scalars(page.limit(runtime.settings.kb_chunk_es_fetch_size))
            ]
    if doc_id is None:
        _switch(runtime, key, _target_count(runtime, target[1]))
        return
    profiles = profiles_for_document(runtime, claims, target=target) if claims else {}
    if not profiles:
        with runtime.database.sync_session() as db, db.begin():
            if job := _owned(db, key):
                _release(job, wait=True)
        return
    with runtime.database.sync_session() as db, db.begin():
        claims = [c for _, c in _rows(db, key, claims, reserve=True, profiles=profiles)]
    if not claims:
        with runtime.database.sync_session() as db, db.begin():
            if job := _owned(db, key):
                _release(job)
        return

    def valid_keys():
        with runtime.database.sync_session() as db:
            return {row.chunk_id for row, _ in _rows(db, key, claims)}

    ops, sample = prepare_operations(claims, profiles)
    errors = write_operations(runtime, profiles[claims[0].data.chunk_id], ops, sample, valid_keys)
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
    key = _claim(runtime)
    if key is None:
        return False
    try:
        settings = runtime.settings
        interval = min(settings.kb_chunk_es_lease_renew_interval_seconds,
                       settings.kb_chunk_es_lease_seconds / 3)
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(_project_page, runtime, key)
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
        logger.warning("目标索引构建失败 knowledge_id=%s cause=%s", key[0], type(exc).__name__)
        with runtime.database.sync_session() as db, db.begin():
            job = _owned(db, key)
            if job is not None:
                job.attempts += 1
                job.error_type = type(exc).__name__[:128]
                job.lease_token = job.lease_expires_at = None
                if job.attempts >= runtime.settings.kb_chunk_es_max_attempts:
                    job.status = "failed"
                else:
                    job.next_at = database_now() + timedelta(seconds=min(60, 2 ** job.attempts))
    return True
