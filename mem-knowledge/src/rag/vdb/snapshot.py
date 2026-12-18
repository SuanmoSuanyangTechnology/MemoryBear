"""按稳定快照读取索引，遇到部分结果时停止。"""

from collections.abc import Iterator, Mapping
from typing import Any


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
