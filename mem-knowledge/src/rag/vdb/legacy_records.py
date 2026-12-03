"""读取历史 ES 逻辑块和检索单元，显式取回部分发行版从 _source 省略的向量。"""

from collections.abc import Iterator
from math import isfinite
from typing import Any

VECTOR_FIELD = "_migration_vector"
# Lucene 在一页命中之间复用 vectorValue 缓冲区。每条搜索结果必须返回独立的数组。
VECTOR_SCRIPT = """
if (doc['vector'].size() == 0) return null;
def values = doc['vector'].vectorValue;
float[] result = new float[values.length];
for (int i = 0; i < values.length; ++i) { result[i] = values[i]; }
return result;
"""


def stream_records(
    client, index: str, query: dict | None = None, *, size: int = 128, mapping: dict | None = None
) -> Iterator[tuple[str, dict[str, Any]]]:
    if mapping is None:
        if not client.indices.exists(index=index):
            return
        mapping = client.indices.get_mapping(index=index)[index]["mappings"]
    vector = mapping.get("properties", {}).get("vector", {})
    options = {}
    if vector.get("type") == "dense_vector":
        options["script_fields"] = {VECTOR_FIELD: {"script": {"source": VECTOR_SCRIPT}}}
    pit = client.open_point_in_time(index=index, keep_alive="5m")["id"]
    cursor = None
    try:
        while True:
            page = client.search(
                pit={"id": pit, "keep_alive": "5m"},
                query=query or {"match_all": {}},
                size=size,
                sort=["_shard_doc"],
                source=True,
                search_after=cursor,
                allow_partial_search_results=False,
                **options,
            )
            if page.get("timed_out") or page.get("_shards", {}).get("failed"):
                raise RuntimeError(f"历史索引扫描不完整 index={index}")
            pit = page.get("pit_id", pit)
            hits = page["hits"]["hits"]
            if not hits:
                return
            for hit in hits:
                src = hit["_source"]
                values = hit.get("fields", {}).get(VECTOR_FIELD, [])
                if src.get("vector") is None and values and values[0] is not None:
                    src["vector"] = values[0] if isinstance(values[0], list) else values
                v = src.get("vector")
                if v is not None and (
                    not isinstance(v, list)
                    or len(v) != vector.get("dims", len(v))
                    or not all(isinstance(x, (float, int)) and isfinite(x) for x in v)
                ):
                    raise ValueError(f"历史向量无效 index={index} id={hit['_id']}")
                yield hit["_id"], src
            next_cursor = hits[-1]["sort"]
            if next_cursor == cursor:
                raise RuntimeError(f"历史索引游标未推进 index={index}")
            cursor = next_cursor
    finally:
        client.close_point_in_time(id=pit)


def logical_record(source):
    if source.get("unit_kind") not in (None, "chunk_record"):
        return None
    meta = dict(source.get("metadata") or {})
    key = source.get("chunk_id") or meta.get("doc_id")
    if not key:
        raise ValueError("缺少逻辑分块 ID")
    for field in ("chunk_type", "parent_id", "source_chunk_id", "question", "answer"):
        if field in source:
            meta[field] = source[field]
    meta["doc_id"] = str(key)
    return str(key), (source.get("page_content", ""), meta, source.get("vector"))
