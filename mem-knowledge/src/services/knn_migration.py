"""按库管理 HNSW 迁移。先 plan，再 apply。对账就绪后用同一代次 switch。"""

from __future__ import annotations

import argparse
import json
import uuid
from dataclasses import asdict, dataclass

from redbear_model import QWEN3_VL_EMBEDDING_DIMENSION
from sqlalchemy import or_, select

from ..application.runtime import ProcessRuntime, get_worker_runtime
from ..integrations.model.views import is_qwen3_vl_embedding_view
from ..models.owned import Chunk, ChunkIndexBuild, Document, Knowledge
from ..models.owned.chunk_jobs import KNN_BUSY, KNN_FORWARD, KnnStage
from ..models.references import Workspace
from ..rag.models.task_runtime import TaskModelFactory
from ..rag.vdb.snapshot import require_complete
from ..rag.vdb.vector_policy import dense_vector_mapping, es_version
from ..rag.vdb.vector_store import collection_name_for_knowledge
from ..repositories.chunk_builds import initialize_build
from ..repositories.chunks import REFERENCE_ONLY, database_now
from ..repositories.parser_configuration import knowledge_configuration
from . import chunk_audit as audit
from .chunk_backfill import index_uuid, inspect_library
from .knn_vectors import index_field

_TRANSITIONS = {
    "switch": {KnnStage.READY: KnnStage.SWITCHING},
    "rollback": {KnnStage.WATCHING: KnnStage.REVERTING},
    "retry": {KnnStage.FAILED: KnnStage.BUILDING, KnnStage.WATCH_FAILED: KnnStage.WATCHING},
    "finish": {
        KnnStage.WATCHING: KnnStage.FINISHED,
        KnnStage.WATCH_FAILED: KnnStage.FINISHED,
    },
    "cancel": {stage: KnnStage.CANCELLED for stage in (*KNN_FORWARD, KnnStage.FAILED)},
}


@dataclass(frozen=True)
class Plan:
    knowledge_id: uuid.UUID
    model: uuid.UUID | None
    source: str
    result: str
    vectors: int = 0
    index_uuid: str | None = None


def _active(kb: Knowledge) -> str:
    return kb.chunk_index_name or collection_name_for_knowledge(kb.id)


def _eligible(kb: Knowledge) -> bool:
    return (
        audit.eligible(kb)
        and kb.embedding_id is not None
        and knowledge_configuration(kb).index_strategy in {"rag", "rag_wiki"}
    )


def plan(runtime: ProcessRuntime, kb_id: uuid.UUID) -> Plan:
    idle = audit.idle_legacy_documents(runtime, kb_id)
    with runtime.database.sync_session() as db:
        kb = db.get(Knowledge, kb_id)
        if kb is None:
            raise ValueError("知识库不存在")
        index, model = _active(kb), kb.embedding_id
        if kb.is_folder or not _eligible(kb):
            return Plan(kb_id, model, index, "inactive_or_not_rag")
        job = db.get(ChunkIndexBuild, kb_id)
        if job is not None and job.status in ("pending", "graph_pending", *KNN_BUSY):
            return Plan(kb_id, model, index, job.status)
        reason = audit.processing(db, kb_id, require_initialized=True, idle_legacy=idle)
        if reason:
            return Plan(kb_id, model, index, reason)
        tenant = db.scalar(select(Workspace.tenant_id).where(Workspace.id == kb.workspace_id))
        pg_exists = db.scalar(
            select(Chunk.chunk_id)
            .join(Document, Document.id == Chunk.document_id)
            .where(
                Chunk.knowledge_id == kb_id,
                Document.kb_id == kb_id,
                Document.chunks_delete_requested_at.is_(None),
                Chunk.deleted.is_(False),
                or_(Chunk.chunk_type.is_(None), Chunk.chunk_type.not_in(REFERENCE_ONLY)),
            )
            .limit(1)
        )
    if pg_exists is None:
        return Plan(kb_id, model, index, "no_pg_chunks")
    config = TaskModelFactory(runtime).resolve_embedding(model, tenant)
    if not is_qwen3_vl_embedding_view(config):
        return Plan(kb_id, model, index, "other_model")
    client = runtime.elasticsearch.sync_client()
    if not client.indices.exists(index=index):
        return Plan(kb_id, model, index, "missing_index")
    field = index_field(client, index)
    if field.get("index") is True:
        return Plan(kb_id, model, index, "already_indexed")
    if (
        field.get("type") != "dense_vector"
        or field.get("index") is not False
        or field.get("dims") != QWEN3_VL_EMBEDDING_DIMENSION
    ):
        return Plan(kb_id, model, index, "incompatible_mapping")
    version = es_version(client.info())
    if not dense_vector_mapping(version, field["dims"])["index"]:
        return Plan(kb_id, model, index, "unsupported_version")
    response = client.count(
        index=index,
        query={
            "bool": {
                "filter": [
                    {"exists": {"field": "vector"}},
                    {"term": {"metadata.knowledge_id": str(kb_id)}},
                ],
                "must_not": [{"term": {"projection_deleted": True}}],
            }
        },
    )
    require_complete(response, "knn_plan")
    total = response["count"]
    return Plan(kb_id, model, index, "eligible" if total else "empty", total,
                index_uuid(client, index))


def _state(job: ChunkIndexBuild) -> dict:
    return {
        "knowledge_id": job.knowledge_id,
        "generation": job.generation,
        "status": job.status,
        "source": job.source_index,
        "target": job.target_index,
        "error": job.error_type,
        "attempts": job.attempts,
        "next_at": job.next_at,
    }


def register(runtime: ProcessRuntime, candidate: Plan) -> dict:
    if candidate.result != "eligible":
        raise ValueError("仅登记符合条件的知识库")
    # 预检只判断基本条件。全量对账和 ES 请求不占用登记事务的行锁。
    receipt = inspect_library(
        runtime, candidate.knowledge_id, "verify", lambda _: None, projection=True,
    )
    idle = audit.idle_legacy_documents(runtime, candidate.knowledge_id)
    with runtime.database.sync_session() as db, db.begin():
        kb = db.get(Knowledge, candidate.knowledge_id, with_for_update={"nowait": True})
        if (
            not kb
            or not _eligible(kb)
            or kb.embedding_id != candidate.model
            or _active(kb) != candidate.source
        ):
            raise ValueError("预检后知识库配置已改变")
        job = db.get(ChunkIndexBuild, kb.id, with_for_update={"nowait": True})
        if job is not None and job.status in ("pending", "graph_pending", *KNN_BUSY):
            return _state(job)
        # 另一调用可能在本次扫描期间已完成登记，先返回同一任务，再判定快照失效。
        if receipt["status"] != "success":
            reason = receipt.get("reason", receipt["status"])
            raise ValueError(f"活动索引对账未通过 {reason}")
        if not candidate.index_uuid or candidate.index_uuid != receipt.get("index_uuid"):
            raise ValueError("预检后来源索引已更换")
        docs = audit.documents(db, kb.id, lock=True)
        if audit.library_stamp(kb, job, docs) != receipt["pg_stamp"]:
            raise ValueError("对账后库或文档已发生变化，请重新预检")
        reason = audit.processing(db, kb.id, require_initialized=True, idle_legacy=idle)
        if reason:
            raise ValueError(f"知识库未就绪 {reason}")
        if job is None:
            job = ChunkIndexBuild(knowledge_id=kb.id)
            db.add(job)
        initialize_build(job, kb, kb.embedding_id, knn=True)
        return _state(job)


def control(runtime, kb_id, generation, action):
    with runtime.database.sync_session() as db, db.begin():
        kb = db.get(Knowledge, kb_id, with_for_update={"nowait": True})
        job = db.get(ChunkIndexBuild, kb_id, with_for_update={"nowait": True})
        if kb is None or job is None or job.generation != generation:
            raise ValueError("请确认当前知识库及任务代次")
        transitions = _TRANSITIONS[action]
        if job.status in transitions.values():
            return _state(job)
        if job.status not in transitions:
            raise ValueError(f"当前阶段 {job.status} 不允许 {action}")
        if action not in {"finish", "cancel"} and not _eligible(kb):
            raise ValueError("知识库不可迁移")
        if job.lease_token and job.lease_expires_at > db.scalar(select(database_now())):
            raise ValueError("Worker 正在处理本批次，请稍后重试")
        job.status = transitions[job.status]
        job.attempts = 0
        job.lease_token = job.lease_expires_at = job.next_at = job.error_type = None
        return _state(job)


def _ids(runtime, kb_id):
    if kb_id:
        yield kb_id
        return
    after = None
    while True:
        with runtime.database.sync_session() as db:
            query = select(Knowledge.id).where(
                Knowledge.status == 1,
                Knowledge.type != "Folder",
                Knowledge.index_strategy.in_(("rag", "rag_wiki")),
            )
            if after is not None:
                query = query.where(Knowledge.id > after)
            page = db.scalars(query.order_by(Knowledge.id).limit(100)).all()
        if not page:
            return
        yield from page
        after = page[-1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "apply", "status", *_TRANSITIONS))
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--knowledge-id", type=uuid.UUID)
    scope.add_argument("--all", action="store_true")
    parser.add_argument("--generation", type=uuid.UUID)
    args = parser.parse_args()
    if args.action in _TRANSITIONS and not (args.generation and args.knowledge_id):
        parser.error("切换、回退和重试等操作需指定 --knowledge-id 和 --generation")
    runtime = get_worker_runtime()
    failed = False
    try:
        for kb_id in _ids(runtime, args.knowledge_id):
            try:
                if args.action == "status":
                    with runtime.database.sync_session() as db:
                        job = db.get(ChunkIndexBuild, kb_id)
                        record = _state(job) if job else {"knowledge_id": kb_id, "status": "none"}
                elif args.action in _TRANSITIONS:
                    record = control(runtime, kb_id, args.generation, args.action)
                else:
                    candidate = plan(runtime, kb_id)
                    if args.action == "apply" and candidate.result == "eligible":
                        record = register(runtime, candidate)
                    else:
                        record = asdict(candidate)
            except Exception as exc:
                failed = True
                record = {"knowledge_id": kb_id, "error": type(exc).__name__}
                if isinstance(exc, ValueError):
                    record["reason"] = str(exc)[:200]
            print(json.dumps(record, default=str, ensure_ascii=False), flush=True)
        return int(failed)
    finally:
        runtime.close_sync()


if __name__ == "__main__":
    raise SystemExit(main())
