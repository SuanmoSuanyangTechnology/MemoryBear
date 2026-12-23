"""索引只保存召回文本和定位信息。问法在同一修订内编号，旧索引不覆盖新修订。"""

import hashlib
import math
from itertools import batched
from uuid import UUID

from elasticsearch import BadRequestError, NotFoundError
from elasticsearch.helpers import async_bulk
from redbear_model import EmbeddingPurpose, EmbeddingRequest, TextEmbeddingContent

from ...api.schemas.qa_entries import normalized
from ...integrations.model.views import is_qwen3_vl_embedding_view
from ..faq.index import FAQTarget, embedding_for, query_vector
from ..retrieval.async_elasticsearch import AsyncChunkStore
from ..vdb.vector_policy import dense_vector_mapping, es_version


def exact_key(text):
    # 避免较长相似问超过 ES keyword 长度限制。
    return hashlib.sha256(normalized(text).encode()).hexdigest()


def projections(lib, row):
    questions = [row["standard_question"], *row["similar_questions"]]
    revision = row["row_version"]
    combined = lib.question_index_mode == "combined"
    units = ["\n".join(questions)] if combined else questions
    for position, question in enumerate(units):
        text = question
        if lib.index_mode == "question_answer":
            text += "\n" + row["standard_answer"]
        yield {
            "_index": lib.index_name,
            "_id": f"{row['id']}:{revision}:{position}",
            "_source": {
                "page_content": text,
                "exact": [exact_key(q) for q in questions] if combined else [exact_key(question)],
                "metadata": {
                    "doc_id": str(row["id"]),
                    "row_version": revision,
                    "position": position,
                    "status": 1,
                },
            },
        }


def model_target(lib, embedding):
    return FAQTarget(
        scope={"workspace_id": lib.workspace_id, "tenant_id": lib.tenant_id, "kb_id": lib.kb_id},
        embedding=embedding,
        top_k=1,
        score_threshold=None,
    )


async def embed_query(runtime, lib, embedding, text):
    target = model_target(lib, embedding)
    return await query_vector(embedding_for(runtime, target), target, text)


async def _embed(model, texts, multimodal):
    if not multimodal:
        return await model.aembed_documents(texts)
    vectors = []
    for text in texts:
        result = await model.aembed_contents(
            EmbeddingRequest(
                purpose=EmbeddingPurpose.INDEX,
                contents=(TextEmbeddingContent(text=text),),
            )
        )
        vectors.append(list(result.vector))
    return vectors


async def _ensure(client, index, dimensions, multimodal):
    if await client.indices.exists(index=index):
        return
    vector = (
        {"type": "dense_vector", "dims": dimensions, "index": False}
        if multimodal
        else dense_vector_mapping(es_version(await client.info()), dimensions)
    )
    try:
        await client.indices.create(
            index=index,
            mappings={
                "dynamic": "strict",
                "properties": {
                    "page_content": {"type": "text", "similarity": "BM25"},
                    "exact": {"type": "keyword"},
                    "vector": vector,
                    "metadata": {
                        "properties": {
                            "doc_id": {"type": "keyword"},
                            "row_version": {"type": "long"},
                            "position": {"type": "integer"},
                            "status": {"type": "integer"},
                        }
                    },
                },
            },
        )
    except BadRequestError as exc:
        if (exc.body or {}).get("error", {}).get("type") != "resource_already_exists_exception":
            raise


async def write(runtime, lib, embedding, rows):
    """批内全部向量和 ES 写入确认后才允许发布该批。"""
    client = await runtime.elasticsearch.client()
    target = model_target(lib, embedding)
    model = embedding_for(runtime, target)
    multimodal = is_qwen3_vl_embedding_view(embedding)
    actions = (a for row in rows if row["is_enabled"] for a in projections(lib, row))
    total = 0
    for batch in batched(actions, runtime.settings.embedding_batch_size):
        texts = [a["_source"]["page_content"] for a in batch]
        vectors = await _embed(model, texts, multimodal)
        for action, vector in zip(batch, vectors, strict=True):
            if not vector or not all(map(math.isfinite, vector)) or not any(vector):
                raise ValueError("问答向量无效")
            action["_source"]["vector"] = vector
        if not total:
            await _ensure(client, lib.index_name, len(vectors[0]), multimodal)
        count, errors = await async_bulk(client, batch)
        if errors or count != len(batch):
            raise RuntimeError("问答索引回执不完整")
        total += count
    if total:
        response = await client.indices.refresh(index=lib.index_name)
        AsyncChunkStore._raise_on_failed_response(response, "qa refresh")
    return total


async def remove_before(client, index, entry_id, revision):
    try:
        response = await client.delete_by_query(
            index=index,
            query={
                "bool": {
                    "filter": [
                        {"term": {"metadata.doc_id": str(entry_id)}},
                        {"range": {"metadata.row_version": {"lt": revision}}},
                    ]
                }
            },
            conflicts="proceed",
            refresh=True,
        )
    except NotFoundError:
        return
    AsyncChunkStore._raise_on_failed_response(response, "qa remove")


async def drop_index(client, kb_id: UUID, generation: UUID):
    await client.indices.delete(index=f"qa_{kb_id.hex}_{generation.hex}", ignore_unavailable=True)
