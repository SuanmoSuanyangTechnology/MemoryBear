"""Workspace statistics queries over Elasticsearch."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from numbers import Integral
from typing import Any

from elasticsearch import Elasticsearch
from memory_storage_schema import MemoryNodeType, get_index_name

from src.infrastructure.persistence.elasticsearch.workspace_statistics_queries import (
    SHORT_TERM_ELIGIBLE_SCRIPT,
)


def _elasticsearch_search_header(label: MemoryNodeType) -> dict[str, Any]:
    return {
        "index": get_index_name(label),
        "allow_partial_search_results": False,
    }


def _elasticsearch_search_body(
    end_user_ids: Sequence[str],
    sub_aggregation: tuple[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    by_end_user: dict[str, Any] = {
        "terms": {
            "field": "end_user_id",
            "size": len(end_user_ids),
        }
    }
    if sub_aggregation is not None:
        name, aggregation = sub_aggregation
        by_end_user["aggs"] = {name: aggregation}
    return {
        "size": 0,
        "query": {
            "bool": {
                "filter": [{"terms": {"end_user_id": list(end_user_ids)}}],
                "must_not": [{"exists": {"field": "delete_at"}}],
            }
        },
        "aggs": {"by_end_user": by_end_user},
    }


def _validate_elasticsearch_response(
    response: Mapping[str, Any],
    operation: str,
) -> None:
    if response.get("error") is not None:
        raise RuntimeError(f"Elasticsearch {operation} failed: {response['error']!r}")
    if response.get("timed_out"):
        raise RuntimeError(f"Elasticsearch {operation} timed out")
    shards = response.get("_shards") or {}
    if isinstance(shards, Mapping) and int(shards.get("failed", 0) or 0):
        raise RuntimeError(
            f"Elasticsearch {operation} shard failures: {shards.get('failures', [])!r}"
        )


def _parse_elasticsearch_buckets(
    response: Mapping[str, Any],
    operation: str,
    sub_aggregation: str | None = None,
) -> dict[str, tuple[int, int]]:
    _validate_elasticsearch_response(response, operation)
    aggregations = response.get("aggregations")
    by_end_user = aggregations.get("by_end_user") if isinstance(aggregations, Mapping) else None
    buckets = by_end_user.get("buckets") if isinstance(by_end_user, Mapping) else None
    if not isinstance(buckets, list):
        raise RuntimeError(f"Elasticsearch {operation} returned invalid aggregation buckets")

    parsed: dict[str, tuple[int, int]] = {}
    for bucket in buckets:
        if not isinstance(bucket, Mapping):
            raise RuntimeError(f"Elasticsearch {operation} returned an invalid bucket")
        key = bucket.get("key_as_string", bucket.get("key"))
        doc_count = bucket.get("doc_count")
        if key is None or not isinstance(doc_count, Integral) or isinstance(doc_count, bool):
            raise RuntimeError(f"Elasticsearch {operation} returned an invalid bucket value")

        statistic_count = int(doc_count)
        if sub_aggregation is not None:
            filtered = bucket.get(sub_aggregation)
            filtered_count = filtered.get("doc_count") if isinstance(filtered, Mapping) else None
            if not isinstance(filtered_count, Integral) or isinstance(filtered_count, bool):
                raise RuntimeError(f"Elasticsearch {operation} returned an invalid sub-aggregation")
            statistic_count = int(filtered_count)
        parsed[str(key)] = (int(doc_count), statistic_count)
    return parsed


def get_elasticsearch_workspace_statistics(
    client: Elasticsearch,
    end_user_ids: Sequence[str],
) -> tuple[dict[str, dict[str, int]], set[str]]:
    """Return emotion counts and users with active Statement documents."""
    if not end_user_ids:
        return {}, set()

    searches = [
        _elasticsearch_search_header(MemoryNodeType.STATEMENT),
        _elasticsearch_search_body(
            end_user_ids,
            ("emotional", {"filter": {"exists": {"field": "emotion_type"}}}),
        ),
    ]
    result = client.msearch(
        searches=searches,
        max_concurrent_searches=1,
    )
    responses = result.get("responses")
    if not isinstance(responses, list) or len(responses) != 1:
        raise RuntimeError("Elasticsearch workspace statistics returned invalid responses")
    if not all(isinstance(response, Mapping) for response in responses):
        raise RuntimeError("Elasticsearch workspace statistics returned an invalid response")
    emotional = _parse_elasticsearch_buckets(
        responses[0],
        "workspace emotional",
        "emotional",
    )

    requested_ids = set(end_user_ids)
    present_ids = (set(emotional)) & requested_ids
    statistics = {
        end_user_id: {
            "emotional_count": emotional.get(end_user_id, (0, 0))[1],
        }
        for end_user_id in end_user_ids
    }
    return statistics, present_ids


def _elasticsearch_short_term_body(
    end_user_ids: Sequence[str],
    now: datetime,
) -> dict[str, Any]:
    eligible_filter = {
        "bool": {
            "filter": [
                {"term": {"speaker": "user"}},
                {"term": {"is_permanent": False}},
                {"exists": {"field": "id"}},
                {"term": {"memo_eligible": True}},
            ],
        },
    }
    body = _elasticsearch_search_body(end_user_ids, ("short_term", {"filter": eligible_filter}))
    body["runtime_mappings"] = {
        "memo_eligible": {
            "type": "boolean",
            "script": {
                "source": SHORT_TERM_ELIGIBLE_SCRIPT,
                "params": {
                    "now": int(now.timestamp() * 1000),
                    "proximity": 72 * 60 * 60 * 1000,
                    "max_span": 168 * 60 * 60 * 1000,
                },
            },
        },
    }
    return body


def get_elasticsearch_short_term_counts(
    client: Elasticsearch,
    end_user_ids: Sequence[str],
    now: datetime,
) -> tuple[dict[str, int], set[str]]:
    """Return eligible counts and users with active Statement documents.

    Presence is measured before eligibility filtering, so a valid zero does
    not cause Neo4j fallback. Statement IDs are ES document IDs on the writer.
    """
    if not end_user_ids:
        return {}, set()
    body = _elasticsearch_short_term_body(end_user_ids, now)
    response = client.search(
        index=get_index_name(MemoryNodeType.STATEMENT),
        body=body,
        allow_partial_search_results=False,
    )
    buckets = _parse_elasticsearch_buckets(response, "short-term memos", "short_term")
    present = set(buckets) & set(end_user_ids)
    return {user_id: buckets[user_id][1] for user_id in present}, present


def get_community_counts(client: Elasticsearch, user_ids: list[str]) -> dict[str, int]:
    counts = {}
    after = None
    while True:
        composite = {"size": 1000, "sources": [{"user": {"terms": {"field": "end_user_id"}}}]}
        if after:
            composite["after"] = after
        response = client.search(
            index=get_index_name(MemoryNodeType.SCENE_COMMUNITY),
            size=0,
            query={
                "bool": {
                    "filter": [{"terms": {"end_user_id": user_ids}}],
                    "must_not": [{"exists": {"field": "delete_at"}}],
                }
            },
            aggregations={"users": {"composite": composite}},
        )
        if response.get("timed_out") or response.get("_shards", {}).get("failed", 0):
            raise RuntimeError("Incomplete ES community count")
        aggregation = response["aggregations"]["users"]
        counts.update(
            {bucket["key"]["user"]: bucket["doc_count"] for bucket in aggregation["buckets"]}
        )
        after = aggregation.get("after_key")
        if not after or not aggregation["buckets"]:
            break
    return counts
