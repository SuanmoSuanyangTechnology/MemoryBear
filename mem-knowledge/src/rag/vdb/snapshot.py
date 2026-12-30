"""按稳定快照读取索引，遇到部分结果时停止。"""

from collections.abc import Iterator, Mapping
from typing import Any
from weakref import WeakSet

from elasticsearch import BadRequestError, Elasticsearch


def require_complete(response: Mapping[str, Any], operation: str) -> None:
    shards = response.get("_shards") or {}
    if response.get("timed_out") or response.get("terminated_early") or shards.get("failed", 0):
        raise RuntimeError(f"ES 返回了不完整的结果 operation={operation}")


def iter_snapshot(
    client: Any, index: str, *, query: dict | None = None, page_size: int = 500,
    include_version: bool = False,
) -> Iterator[dict]:
    response = client.open_point_in_time(
        index=index, keep_alive="2m", allow_partial_search_results=False,
    )
    require_complete(response, "open_point_in_time")
    pit = response["id"]
    after = None
    try:
        while True:
            response = client.search(
                pit={"id": pit, "keep_alive": "2m"},
                query=query or {"match_all": {}}, sort=["_shard_doc"],
                size=page_size, search_after=after, seq_no_primary_term=True,
                version=include_version,
                source_excludes=["vector"], track_total_hits=False,
                allow_partial_search_results=False,
            )
            pit = response.get("pit_id", pit)
            require_complete(response, "search_point_in_time")
            hits = response["hits"]["hits"]
            if not hits:
                break
            yield from hits
            cursor = hits[-1]["sort"]
            if cursor == after:
                raise RuntimeError("ES 快照分页游标未推进")
            after = cursor
    finally:
        client.close_point_in_time(id=pit)


# ES 8.16 可能复用同一段内的 float[]。逐命中复制，避免一页的向量变成最后一条。
_VECTOR_SCRIPT = """
if (doc['vector'].size() == 0) return null;
float[] v = doc['vector'].vectorValue;
float[] result = new float[v.length];
for (int i = 0; i < v.length; ++i) { result[i] = v[i]; }
return result;
"""


# 同一客户端只探测一次，避免对每页都发送已知不受支持的请求。
_SCRIPT_CLIENTS: WeakSet[Elasticsearch] = WeakSet()


def search_with_vectors(client: Any, **request: Any):
    """旧索引可能从 _source 排除了向量，仅在 ES 明确不支持时切到脚本字段。"""
    if not isinstance(client, Elasticsearch) or client not in _SCRIPT_CLIENTS:
        try:
            return client.search(docvalue_fields=["vector"], **request)
        except BadRequestError as exc:
            reason = str(exc)
            if "dense_vector" not in reason or "doesn't support docvalue_fields" not in reason:
                raise
            if isinstance(client, Elasticsearch):
                _SCRIPT_CLIENTS.add(client)
    result = client.search(
        script_fields={"vector": {"script": {"source": _VECTOR_SCRIPT}}},
        **request,
    )
    for hit in result["hits"]["hits"]:
        if hit.get("fields", {}).get("vector") == [None]:
            hit["fields"].pop("vector")
    return result
