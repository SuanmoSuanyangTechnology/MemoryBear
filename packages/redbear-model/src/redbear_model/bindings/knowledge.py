"""知识库、文档解析和索引任务，按本地 API 或独立知识库的存储结构读取。"""

from collections import defaultdict

from .source import Source

_SLOTS = {
    "llm_id": "llm",
    "embedding_id": "embedding",
    "reranker_id": "rerank",
    "image2text_id": "vision",
    "audio2text_id": "audio",
    "video2text_id": "video",
}
_DOC = {"vision_model_id": "vision", "audio_model_id": "audio", "video_model_id": "video"}
_ACTIVE = """k.workspace_id = ANY(:spaces) AND k.status IN (0,1)
             AND k.type IS DISTINCT FROM 'Folder' AND k.permission_id IS DISTINCT FROM 'Share'"""


def read(src: Source) -> None:
    if src.query.impact:
        # 兼容原删除检查，按知识库、模型合并多个槽位，不包含文档或构建任务。
        for row in src.rows("""
            SELECT id, name, llm_id, embedding_id, reranker_id, image2text_id,
                   audio2text_id, video2text_id FROM knowledges
            WHERE (:public OR workspace_id = ANY(:spaces))
              AND ARRAY[llm_id, embedding_id, reranker_id, image2text_id,
                        audio2text_id, video2text_id] && CAST(:models AS uuid[])
            ORDER BY name, id
        """):
            slots = defaultdict(list)
            for key, kind in _SLOTS.items():
                if row[key] in src.wanted:
                    slots[row[key]].append(kind)
            for mid, names in slots.items():
                src.data.impacts.append({
                    "type": "knowledge", "id": str(row.id), "name": row.name or "",
                    "detail": "占用模型位: " + ", ".join(names), "config_id": str(mid),
                })
        return
    local = src.db.info.get("community_api")
    for row in src.rows(f"""
        SELECT k.id, k.workspace_id, k.name, k.llm_id, k.embedding_id, k.reranker_id,
               k.image2text_id, k.audio2text_id, k.video2text_id
        FROM knowledges k WHERE {_ACTIVE}
          AND (CAST(:models AS uuid[]) IS NULL OR ARRAY[k.llm_id, k.embedding_id, k.reranker_id,
               k.image2text_id, k.audio2text_id, k.video2text_id] && CAST(:models AS uuid[]))
    """):
        for key, kind in _SLOTS.items():
            src.add(
                row[key],
                "knowledges",
                row.id,
                row.workspace_id,
                key,
                kind,
                label=row.name,
            )
    if local:
        return
    for row in src.rows(f"""
        SELECT d.id, k.workspace_id, k.name, p.vision_model_id, p.audio_model_id, p.video_model_id
        FROM document_parser_configs p JOIN documents d ON p.document_id=d.id
        JOIN knowledges k ON k.id=d.kb_id WHERE {_ACTIVE} AND d.chunks_delete_requested_at IS NULL
          AND (CAST(:models AS uuid[]) IS NULL OR ARRAY[p.vision_model_id, p.audio_model_id,
               p.video_model_id] && CAST(:models AS uuid[]))
    """):
        for key, kind in _DOC.items():
            src.add(
                row[key],
                "document_parser_configs",
                row.id,
                row.workspace_id,
                key,
                kind,
                label=row.name,
            )
    for row in src.rows(f"""
        SELECT k.id, k.workspace_id, k.name, b.target_embedding_id
        FROM chunk_index_builds b JOIN knowledges k ON k.id=b.knowledge_id WHERE {_ACTIVE}
          AND b.status NOT IN ('done', 'failed', 'knn_finished', 'knn_reverted', 'knn_cancelled')
          AND (CAST(:models AS uuid[]) IS NULL OR b.target_embedding_id = ANY(:models))
    """):
        src.add(
            row.target_embedding_id,
            "chunk_index_builds",
            row.id,
            row.workspace_id,
            "target_embedding_id",
            "embedding",
            label=row.name,
        )
    # 问答库成功发布前，目标模型只保存在重建任务中。
    for row in src.rows(f"""
        SELECT j.id, k.workspace_id, k.name, j.args->>'embedding_id' AS target_embedding_id
        FROM qa_jobs j JOIN knowledges k ON k.id=j.kb_id WHERE {_ACTIVE}
          AND j.kind='rebuild' AND j.status IN ('pending', 'running')
          AND (CAST(:models AS uuid[]) IS NULL
               OR CAST(j.args->>'embedding_id' AS uuid) = ANY(:models))
    """):
        src.add(
            row.target_embedding_id,
            "qa_jobs",
            row.id,
            row.workspace_id,
            "args.embedding_id",
            "embedding",
            label=row.name,
        )
