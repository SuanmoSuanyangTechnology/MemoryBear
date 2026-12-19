"""索引切换与同模型迁移。调用方已锁定知识库，活动模型与活动索引成对读取。"""

import uuid

from ..errors import KnowledgeError
from ..models.owned import ChunkIndexBuild
from ..models.owned.chunk_jobs import KNN_BUSY, KnnStage
from ..rag.vdb.vector_store import collection_name_for_knowledge


async def switch_embedding_index(db, kb, target):
    """调用方持有库锁。新旧向量维度可能不同，不能复用原索引。"""
    if target is None:
        raise KnowledgeError.from_code("KB_EMBEDDING_MODEL_CONFIG_INVALID")
    job = await db.get(ChunkIndexBuild, kb.id, with_for_update=True)
    if job is not None and job.status in ("pending", *KNN_BUSY):
        raise KnowledgeError.from_code("KB_CONFLICT", diagnostic="index migration in progress")
    kb.chunk_index_name = f"{collection_name_for_knowledge(kb.id)}_build_{uuid.uuid4().hex}"


def initialize_build(job, kb, target, *, knn: bool = False) -> None:
    # 回退也从最新 PG 正文生成一套新索引，不能直接接回已有写入差异的老索引。
    job.generation = uuid.uuid4()
    job.source_embedding_id = kb.embedding_id
    job.source_index = kb.chunk_index_name or collection_name_for_knowledge(kb.id)
    job.target_embedding_id = target
    job.target_index = f"{collection_name_for_knowledge(kb.id)}_build_{job.generation.hex}"
    job.status = KnnStage.BUILDING if knn else "pending"
    job.attempts = 0
    job.lease_token = job.lease_expires_at = job.next_at = job.error_type = None
