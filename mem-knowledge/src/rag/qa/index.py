"""索引只保存召回文本和定位信息。问法在同一修订内编号，旧索引不覆盖新修订。"""

import hashlib
import math
from itertools import batched
from uuid import UUID

from elasticsearch import BadRequestError, NotFoundError
from elasticsearch.helpers import async_bulk, async_scan
from redbear_model import EmbeddingPurpose, EmbeddingRequest, TextEmbeddingContent

from ...api.schemas.qa_entries import normalized
from ...integrations.model.views import is_qwen3_vl_embedding_view
from ..faq.index import FAQTarget, embedding_for, query_vector
from ..retrieval.async_elasticsearch import AsyncChunkStore
from ..vdb.vector_policy import dense_vector_mapping, es_version


def exact_key(text):
    # 避免较长相似问超过 ES keyword 长度限制。
    return hashlib.sha256(normalized(text).encode()).hexdigest()


def projection_text(lib, questions, answer, position):
    text = "\n".join(questions) if lib.question_index_mode == "combined" else questions[position]
    return text + "\n" + answer if lib.index_mode == "question_answer" else text


def _key(identity, revision, position, attempt):
    base = f"{identity}:{revision}:{position}"
    return f"{base}:{attempt}" if attempt else base


def projections(lib, row, attempt=None):
    questions = [row["standard_question"], *row["similar_questions"]]
    revision = row["row_version"]
    combined = lib.question_index_mode == "combined"
    for position in range(1 if combined else len(questions)):
        question = questions[position]
        text = projection_text(lib, questions, row["standard_answer"], position)
        yield {
            "_index": lib.index_name,
            "_id": _key(row["id"], revision, position, attempt),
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


async def write(runtime, lib, embedding, rows, *, attempt=None):
    """批内全部向量和 ES 写入确认后才允许发布该批。"""
    client = await runtime.elasticsearch.client()
    target = model_target(lib, embedding)
    model = embedding_for(runtime, target)
    multimodal = is_qwen3_vl_embedding_view(embedding)
    actions = (a for row in rows if row["is_enabled"] for a in projections(lib, row, attempt))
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


async def snapshot(client, lib, entry_id, revision):
    """只为停用和删除保留当前条目的原始向量。回滚不依赖模型再次可用。"""
    query = {
        "query": {
            "bool": {
                "filter": [
                    {"term": {"metadata.doc_id": str(entry_id)}},
                    {"term": {"metadata.row_version": revision}},
                ]
            }
        }
    }
    try:
        return [
            {"_id": hit["_id"], "_index": lib.index_name, "_source": hit["_source"]}
            async for hit in async_scan(
                client, index=lib.index_name, query=query, allow_partial_search_results=False
            )
        ]
    except NotFoundError:
        return []


async def restore(client, actions):
    count, errors = await async_bulk(client, actions, refresh=True)
    if errors or count != len(actions):
        raise RuntimeError("未能恢复问答原修订")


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
    if response.get("version_conflicts") or response["deleted"] != response["total"]:
        raise RuntimeError("问答旧修订未完整撤回")


async def cleanup(client, index, entry_id, *, before=None, attempt=None, revision=None, units=None):
    if before is not None:
        await remove_before(client, index, entry_id, before)
        return
    # 按确切 ID 删除，连未 refresh 的部分写入也一起撤回，不碰并发请求的候选。
    for positions in batched(range(units), 500):
        ops = [{"delete": {"_id": _key(entry_id, revision, pos, attempt)}} for pos in positions]
        try:
            response = await client.bulk(index=index, operations=ops, refresh=True)
        except NotFoundError:
            return
        if len(response["items"]) != len(ops) or any(
            item["delete"]["status"] not in (200, 404) for item in response["items"]
        ):
            raise RuntimeError("未能撤回问答候选")


async def drop_index(client, kb_id: UUID, generation: UUID):
    await client.indices.delete(index=f"qa_{kb_id.hex}_{generation.hex}", ignore_unavailable=True)
