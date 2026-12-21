"""Synchronous Elasticsearch adapter for RAG memory re-embedding.

Ports the API's ``rag.reembedding`` scan/write to the shared blocking client.
The RAG memory type has its own index (``rag_memory_current``) so it cannot go
through the graph scan path; the cursor is the ES ``search_after`` sort tuple,
persisted in the same Redis key as before.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

from elasticsearch.helpers import bulk
from memory_storage_schema import (
    MemoryNodeType,
    get_embedding_field_name,
    get_index_name,
)

from src.application.ports.reembed import (
    INVENTORY_CHUNK_SIZE,
    SCAN_PAGE_SIZE,
    ReembedRagStore,
)
from src.infrastructure.elasticsearch import ElasticsearchManager

logger = logging.getLogger(__name__)

INDEX_NAME = get_index_name(MemoryNodeType.RAG_MEMORY)
_TEXT_FIELD = "content"
_SOURCE_FIELDS = ("id", "content", "dialog_at")
_SORT: list[dict[str, Any]] = [
    {"dialog_at": {"order": "asc", "missing": "_last"}},
    {"id": {"order": "asc"}},
]


def _base_query(end_user_id: str) -> dict[str, Any]:
    return {
        "bool": {
            "filter": [
                {"term": {"end_user_id": end_user_id}},
                {"bool": {"must_not": [{"exists": {"field": "delete_at"}}]}},
            ]
        }
    }


class ElasticsearchRagReembedStore(ReembedRagStore):
    def __init__(self, client: ElasticsearchManager) -> None:
        self._client = client

    def inventory_end_users(
        self, end_user_ids: Sequence[str]
    ) -> dict[str, int]:
        if not end_user_ids:
            return {}
        ids = list(dict.fromkeys(str(end_user_id) for end_user_id in end_user_ids))
        counts: dict[str, int] = {}
        for start in range(0, len(ids), INVENTORY_CHUNK_SIZE):
            chunk = ids[start : start + INVENTORY_CHUNK_SIZE]
            query = {
                "bool": {
                    "filter": [
                        {"terms": {"end_user_id": chunk}},
                        {"bool": {"must_not": [{"exists": {"field": "delete_at"}}]}},
                    ]
                }
            }
            result = self._client.client().search(
                index=INDEX_NAME,
                query=query,
                size=0,
                aggs={
                    "by_user": {
                        "terms": {
                            "field": "end_user_id",
                            "size": len(chunk),
                        }
                    }
                },
            )
            buckets = (
                (result.get("aggregations") or {})
                .get("by_user", {})
                .get("buckets", [])
            )
            for bucket in buckets:
                key = str(bucket["key"])
                counts[key] = counts.get(key, 0) + int(bucket["doc_count"])
        for user_id in ids:
            counts.setdefault(user_id, 0)
        return counts

    def scan_messages(
        self,
        end_user_id: str,
        *,
        cursor: str | None = None,
        limit: int = SCAN_PAGE_SIZE,
    ) -> tuple[list[dict[str, Any]], str | None]:
        search_after = json.loads(cursor) if cursor else None
        result = self._client.client().search(
            index=INDEX_NAME,
            query=_base_query(end_user_id),
            size=limit,
            sort=_SORT,
            search_after=search_after,
            source_includes=list(_SOURCE_FIELDS),
        )
        hits = (result.get("hits") or {}).get("hits", [])
        nodes: list[dict[str, Any]] = []
        for hit in hits:
            source = hit.get("_source")
            source = source if isinstance(source, dict) else {}
            nodes.append(
                {
                    "id": source.get("id") or hit.get("_id"),
                    _TEXT_FIELD: source.get(_TEXT_FIELD),
                }
            )
        if len(hits) >= limit:
            last_sort = hits[-1].get("sort") if hits else None
            if not isinstance(last_sort, (list, tuple)) or not last_sort:
                raise RuntimeError(
                    "Elasticsearch search returned a full page without sort values"
                )
            next_cursor = json.dumps(list(last_sort))
        else:
            next_cursor = None
        return nodes, next_cursor

    def update_embeddings(
        self,
        updates: Sequence[tuple[str, Sequence[float]]],
        dimension: int,
    ) -> tuple[int, int]:
        if not updates:
            return 0, 0
        field = get_embedding_field_name(MemoryNodeType.RAG_MEMORY, dimension)
        actions = [
            {
                "_op_type": "update",
                "_index": INDEX_NAME,
                "_id": node_id,
                "doc": {field: list(vector)},
            }
            for node_id, vector in updates
        ]
        success, errors = bulk(
            self._client.client(),
            actions,
            refresh="wait_for",
            raise_on_error=False,
            stats_only=False,
        )
        if errors:
            logger.warning(
                "rag re-embed bulk update partial failure: failed=%s success=%s",
                len(errors),
                success,
            )
        return int(success), len(errors)


__all__ = ["INDEX_NAME", "ElasticsearchRagReembedStore"]
