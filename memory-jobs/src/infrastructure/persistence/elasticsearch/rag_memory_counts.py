"""Count undeleted RAG messages for the dashboard workspace snapshot."""

from elasticsearch import Elasticsearch
from memory_storage_schema import MemoryNodeType, get_index_name

from src.infrastructure.elasticsearch import ElasticsearchManager

# Mirror the API's stats client budget: 20s per attempt, at most two retries,
# so one call stays within the dashboard's 60s wait budget. The Celery task
# calls this synchronously; the socket timeout bounds the call and no shared
# worker thread can be left running after a timeout.
_REQUEST_TIMEOUT_SECONDS = 20
_MAX_RETRIES = 2
# Keep each terms filter and aggregation well below Elasticsearch's
# index.max_terms_count / search.max_buckets limits.
_USER_BATCH_SIZE = 5000


class RagMemoryCounts:
    def __init__(self, elasticsearch: ElasticsearchManager) -> None:
        self._elasticsearch = elasticsearch

    def by_user(self, user_ids: list[str]) -> dict[str, int]:
        client = self._elasticsearch.client().options(
            request_timeout=_REQUEST_TIMEOUT_SECONDS,
            max_retries=_MAX_RETRIES,
            retry_on_timeout=False,
        )
        counts: dict[str, int] = {}
        for start in range(0, len(user_ids), _USER_BATCH_SIZE):
            batch = user_ids[start : start + _USER_BATCH_SIZE]
            for user_id, count in self._aggregate(client, batch).items():
                counts[user_id] = counts.get(user_id, 0) + count
        return counts

    @staticmethod
    def _aggregate(client: Elasticsearch, user_ids: list[str]) -> dict[str, int]:
        result = client.search(
            index=get_index_name(MemoryNodeType.RAG_MEMORY),
            size=0,
            query={
                "bool": {
                    "filter": [
                        {"bool": {"must_not": [{"exists": {"field": "delete_at"}}]}},
                        {"terms": {"end_user_id": user_ids}},
                    ]
                }
            },
            aggs={"by_user": {"terms": {"field": "end_user_id", "size": len(user_ids)}}},
            allow_partial_search_results=False,
        )
        if result.get("timed_out") or result.get("_shards", {}).get("failed"):
            raise RuntimeError("RAG memory count query incomplete")
        buckets = (result.get("aggregations") or {}).get("by_user", {}).get("buckets", [])
        return {str(bucket["key"]): int(bucket["doc_count"]) for bucket in buckets}
