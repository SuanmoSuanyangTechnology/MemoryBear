"""索引切换与同模型迁移。调用方已锁定知识库，活动模型与活动索引成对读取。"""

import uuid

from redbear_model.bindings import client as model_bindings
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..errors import KnowledgeError
from ..models.owned import Chunk, ChunkIndexBuild, Document, Knowledge
from ..models.owned.chunk_jobs import KNN_BUSY, KnnStage
from ..rag.vdb.vector_store import collection_name_for_knowledge


def build_index_name(kb_id: uuid.UUID, generation: uuid.UUID) -> str:
    """换模型重解析和同模型迁移共用历史索引清理所识别的命名格式。"""
    return f"{collection_name_for_knowledge(kb_id)}_build_{generation.hex}"


async def switch_embedding_index(
    db: AsyncSession, kb: Knowledge, target: uuid.UUID | None, *, tenant_id: uuid.UUID,
) -> bool:
    """调用方持有库锁。返回是否已登记后台构建，登记后由 worker 切换模型和索引。"""
    if target is None:
        raise KnowledgeError.from_code("KB_EMBEDDING_MODEL_CONFIG_INVALID")
    job = await db.get(ChunkIndexBuild, kb.id, with_for_update=True)
    if job is not None and job.status in ("pending", "graph_pending", *KNN_BUSY):
        raise KnowledgeError.from_code("KB_CONFLICT", diagnostic="index migration in progress")
    # 未接管的旧块还依赖当前 ES，不能先移走唯一可读的索引。
    pending = select(Document.id).where(
        Document.kb_id == kb.id,
        Document.chunks_delete_requested_at.is_(None),
        ~Document.chunks_initialized,
        # 历史登记数可能为零，已就绪的文档也要先确认 ES 实际内容。
        (Document.chunk_num > 0)
        | (Document.progress == 1)
        | select(Chunk.chunk_id).where(Chunk.document_id == Document.id).exists(),
    )
    if await db.scalar(select(pending.exists())):
        raise KnowledgeError.from_code("KB_CONFLICT", diagnostic="historical chunks pending")
    _, _, protected = await model_bindings.embedding_switch(tenant_id, kb.embedding_id, target)
    if protected:
        if job is None:
            job = ChunkIndexBuild(knowledge_id=kb.id)
            db.add(job)
        initialize_build(job, kb, target)
        return True
    kb.chunk_index_name = build_index_name(kb.id, uuid.uuid4())
    return False


def initialize_build(job, kb, target, *, knn: bool = False) -> None:
    # 回退也从最新 PG 正文生成一套新索引，不能直接接回已有写入差异的老索引。
    job.generation = uuid.uuid4()
    job.source_embedding_id = kb.embedding_id
    job.source_index = kb.chunk_index_name or collection_name_for_knowledge(kb.id)
    job.target_embedding_id = target
    job.target_index = build_index_name(kb.id, job.generation)
    job.status = KnnStage.BUILDING if knn else "pending"
    job.attempts = 0
    job.lease_token = job.lease_expires_at = job.next_at = job.error_type = None
