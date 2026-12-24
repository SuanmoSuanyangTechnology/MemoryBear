"""知识库、文档解析和索引任务，查询仅在 mem-knowledge 的会话内运行。"""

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
    if src.query.history:
        # 历史索引和任务可能来自已停用的空间，不能只看当前生效的绑定。
        for row in src.rows("""
            SELECT DISTINCT k.embedding_id FROM knowledges k WHERE k.workspace_id = ANY(:spaces)
              AND k.embedding_id = ANY(:models) AND (k.chunk_index_name IS NOT NULL
                OR k.doc_num IS DISTINCT FROM 0 OR k.chunk_num IS DISTINCT FROM 0
                OR EXISTS (SELECT FROM documents d WHERE d.kb_id=k.id)
                OR EXISTS (SELECT FROM chunks c WHERE c.knowledge_id=k.id)
                OR EXISTS (SELECT FROM wiki_faqs f WHERE f.kb_id=k.id))
        """):
            src.prior(row.embedding_id)
        for row in src.rows("""
            SELECT DISTINCT b.source_embedding_id, b.target_embedding_id
            FROM chunk_index_builds b JOIN knowledges k ON k.id=b.knowledge_id
            WHERE k.workspace_id=ANY(:spaces) AND
                (b.source_embedding_id=ANY(:models) OR b.target_embedding_id=ANY(:models))
        """):
            src.prior(row.source_embedding_id, row.target_embedding_id)
        return
    if src.changed in (None, "knowledges"):
        for row in src.rows(
            f"""
            SELECT k.id, k.workspace_id, k.name, k.llm_id, k.embedding_id, k.reranker_id,
                   k.image2text_id, k.audio2text_id, k.video2text_id, k.chunk_index_name, k.chunk_num
            FROM knowledges k WHERE {_ACTIVE}
        """,
            "k.id",
        ):
            for key, kind in _SLOTS.items():
                src.add(
                    row[key],
                    "knowledges",
                    row.id,
                    row.workspace_id,
                    key,
                    kind,
                    f"knowledge:{row.id}:{key}",
                    label=row.name,
                    index=[row.chunk_index_name, row.chunk_num] if kind == "embedding" else None,
                )
    if src.changed in (None, "knowledges", "documents", "document_parser_configs"):
        for row in src.rows(
            f"""
            SELECT d.id, k.workspace_id, k.name, p.vision_model_id, p.audio_model_id, p.video_model_id
            FROM document_parser_configs p JOIN documents d ON p.document_id=d.id
            JOIN knowledges k ON k.id=d.kb_id WHERE {_ACTIVE} AND d.chunks_delete_requested_at IS NULL
        """,
            "k.id" if src.changed == "knowledges" else "d.id",
        ):
            for key, kind in _DOC.items():
                src.add(
                    row[key],
                    "document_parser_configs",
                    row.id,
                    row.workspace_id,
                    key,
                    kind,
                    f"document:{row.id}:{key}",
                    label=row.name,
                )
    if src.changed in (None, "knowledges", "chunk_index_builds"):
        for row in src.rows(
            f"""
            SELECT k.id, k.workspace_id, k.name, b.generation, b.status, b.source_embedding_id,
                   b.target_embedding_id, b.source_index, b.target_index
            FROM chunk_index_builds b JOIN knowledges k ON k.id=b.knowledge_id WHERE {_ACTIVE}
        """,
            "k.id",
        ):
            if row.status in ("done", "knn_finished", "knn_reverted", "knn_cancelled"):
                continue
            for side in ("source", "target"):
                key = f"{side}_embedding_id"
                src.add(
                    row[key],
                    "chunk_index_builds",
                    row.id,
                    row.workspace_id,
                    key,
                    "embedding",
                    f"build:{row.generation}:{side}",
                    label=row.name,
                    effective=side == "target",
                    index=[row.status, row[f"{side}_index"]],
                )
