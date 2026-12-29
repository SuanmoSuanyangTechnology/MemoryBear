"""Scene-community reads preserving ES-first/Neo4j fallback and pagination."""

from __future__ import annotations

from datetime import datetime

from elasticsearch import NotFoundError

from src.common.normalization import datetime_to_epoch_ms
from src.infrastructure.cypher.memory_summary import SUMMARY_DETAILS_QUERY, SUMMARY_OVERVIEW_QUERY
from src.infrastructure.cypher.scene_community import (
    COMMUNITY_DETAILS_QUERY,
    COMMUNITY_OVERVIEW_QUERY,
)
from src.infrastructure.elasticsearch import ElasticsearchManager
from src.infrastructure.neo4j import Neo4jManager

COMMUNITY_FIELDS = (
    "id",
    "topic_name",
    "topic_scope",
    "summary",
    "category_l1",
    "member_count",
    "created_at",
    "updated_at",
)

SCENE_FIELDS = (
    "id",
    "topic_scope",
    "content",
    "scene_community_id",
    "ended_at",
    "started_at",
    "created_at",
)


SCENE_SORT = [
    {
        "_script": {
            "type": "number",
            "order": "desc",
            "script": {
                "lang": "painless",
                "source": """
for (def field : params.fields) {
    if (doc.containsKey(field) && doc[field].size() > 0) {
        return doc[field].value.toInstant().toEpochMilli();
    }
}
return Long.MIN_VALUE;
""",
                "params": {"fields": ["ended_at", "started_at", "created_at"]},
            },
        }
    },
    {"id": "asc"},
]


class SceneCommunityNotFoundError(ValueError):
    """The business ID is absent from the authorized user's graph."""


def _summary_created_at(value: int | str | None) -> int | None:
    """Parse each timestamp separately so a malformed date cannot abort the query."""
    if not isinstance(value, str):
        return value
    try:
        return datetime_to_epoch_ms(datetime.fromisoformat(value))
    except (ValueError, OverflowError):
        return None


class EpisodicMemoryRepository:
    def __init__(
        self,
        elasticsearch: ElasticsearchManager,
        neo4j: Neo4jManager,
        read_backend: str = "elasticsearch",
    ) -> None:
        self.elasticsearch = elasticsearch
        self.neo4j = neo4j
        self.read_backend = read_backend.strip().lower()

    async def summary_overview(
        self, uid: str, since: int | None, episodic_type: str, keyword: str
    ) -> dict:
        rows = await self.neo4j.read_query(
            SUMMARY_OVERVIEW_QUERY,
            uid=uid,
            since=since,
            episodic_type=episodic_type,
            keyword=keyword,
        )
        result = rows[0]
        items = []
        for item in result["episodic_memories"]:
            created = _summary_created_at(item["created_at"])
            if since is not None and (created is None or created < since):
                continue
            item["created_at"] = created
            items.append(item)
        # Match Cypher's ORDER BY created DESC (nulls first), elementId(s).
        items.sort(
            key=lambda row: (row["created_at"] is not None, -(row["created_at"] or 0), row["id"])
        )
        result["episodic_memories"] = items
        return result

    async def summary_details(self, uid: str, summary_id: str) -> dict | None:
        rows = await self.neo4j.read_query(SUMMARY_DETAILS_QUERY, uid=uid, summary_id=summary_id)
        if not rows:
            return None
        row = rows[0]
        row["created_at"] = _summary_created_at(row["created_at"])
        return row

    @staticmethod
    def _ensure_complete_response(result):
        if result.get("timed_out") or result.get("_shards", {}).get("failed", 0):
            raise RuntimeError("Incomplete Elasticsearch response")

    @staticmethod
    def _user_query(uid):
        return {
            "bool": {
                "filter": [{"term": {"end_user_id": uid}}],
                "must_not": [{"exists": {"field": "delete_at"}}],
            }
        }

    async def overview(self, uid, category, keyword, sort, page, pagesize):
        if self.read_backend == "neo4j":
            return await self._neo_overview(uid, category, keyword, sort, page, pagesize)
        try:
            result = await self._es_overview(
                await self.elasticsearch.client(), uid, category, keyword, sort, page, pagesize
            )
        except NotFoundError:
            result = None
        if result is not None:
            return result
        return await self._neo_overview(uid, category, keyword, sort, page, pagesize)

    async def _es_overview(self, client, uid, category, keyword, sort, page, pagesize):
        """Filter, sort and read the community page with its totals."""
        query = self._user_query(uid)
        if category:
            query["bool"]["filter"].append({"term": {"category_l1": category}})
        if keyword:
            query["bool"]["filter"].append(await self._keyword_filter(client, uid, keyword))
        sorting = []
        if sort == "scene_count_desc":
            sorting.append({"member_count": {"order": "desc", "missing": 0}})
        time_field = "created_at" if sort == "created_at_desc" else "updated_at"
        sorting.extend([{time_field: {"order": "desc", "missing": "_last"}}, {"id": "asc"}])
        response = await client.search(
            index="scene_community_current",
            query=query,
            from_=(page - 1) * pagesize,
            size=pagesize,
            sort=sorting,
            track_total_hits=True,
            source_includes=list(COMMUNITY_FIELDS),
            aggregations={
                "all_communities": {
                    "global": {},
                    "aggs": {"user": {"filter": self._user_query(uid)}},
                },
            },
        )
        self._ensure_complete_response(response)
        total = response["aggregations"]["all_communities"]["user"]["doc_count"]
        filtered = response["hits"]["total"]["value"]
        if not filtered:
            return None
        items = [
            dict(hit["_source"], scene_count=hit["_source"].get("member_count") or 0)
            for hit in response["hits"]["hits"]
        ]
        return dict(
            total=total,
            items=items,
            page=dict(
                page=page, pagesize=pagesize, total=filtered, hasnext=page * pagesize < filtered
            ),
        )

    async def _keyword_filter(self, client, uid, keyword):
        """Combine community text matches with parent IDs of matching scenes."""
        escaped = keyword.replace("\\", "\\\\").replace("*", "\\*").replace("?", "\\?")

        def wildcard(field):
            return {
                "wildcard": {
                    field + ".literal": {"value": "*" + escaped + "*", "case_insensitive": True}
                }
            }

        scene_query = self._user_query(uid)
        scene_query["bool"]["filter"].append(wildcard("content"))
        parent_ids = []
        composite = {
            "size": 1000,
            "sources": [{"community": {"terms": {"field": "scene_community_id"}}}],
        }
        while True:
            result = await client.search(
                index="scene_summary_current",
                query=scene_query,
                size=0,
                track_total_hits=False,
                aggregations={"parents": {"composite": composite}},
            )
            self._ensure_complete_response(result)
            parents = result["aggregations"]["parents"]
            parent_ids.extend(
                bucket["key"]["community"]
                for bucket in parents["buckets"]
                if bucket["key"].get("community")
            )
            after = parents.get("after_key")
            if not parents["buckets"] or not after:
                break
            composite["after"] = after
        should = [wildcard(field) for field in ("topic_name", "topic_scope", "summary")]
        for offset in range(0, len(parent_ids), 65536):
            should.append({"terms": {"id": parent_ids[offset : offset + 65536]}})
        return {"bool": {"should": should, "minimum_should_match": 1}}

    @staticmethod
    def _details_result(community, items, total, page, pagesize):
        return dict(
            community,
            items=items,
            scene_count=total,
            page=dict(page=page, pagesize=pagesize, total=total, hasnext=page * pagesize < total),
        )

    async def details(self, uid, community_id, page=1, pagesize=20):
        if self.read_backend == "neo4j":
            return await self._neo_details(uid, community_id, page, pagesize)
        client = await self.elasticsearch.client()
        try:
            query = self._user_query(uid)
            query["bool"]["filter"].append({"term": {"id": community_id}})
            community_result = await client.search(
                index="scene_community_current",
                query=query,
                size=1,
                source_includes=list(COMMUNITY_FIELDS),
            )
            self._ensure_complete_response(community_result)
            communities = community_result["hits"]["hits"]
            if communities:
                community = communities[0]["_source"]
                query = self._user_query(uid)
                query["bool"]["filter"].append({"term": {"scene_community_id": community_id}})
                options = {
                    "index": "scene_summary_current",
                    "query": query,
                    "sort": SCENE_SORT,
                    "track_total_hits": True,
                    "from_": (page - 1) * pagesize,
                    "size": pagesize,
                    "source_includes": list(SCENE_FIELDS),
                }
                result = await client.search(**options)
                self._ensure_complete_response(result)
                total = result["hits"]["total"]["value"]
                items = [hit["_source"] for hit in result["hits"]["hits"]]
                return self._details_result(community, items, total, page, pagesize)
        except NotFoundError:
            pass
        return await self._neo_details(uid, community_id, page, pagesize)

    async def _neo_details(self, uid, community_id, page=1, pagesize=20):
        rows = await self.neo4j.read_query(
            COMMUNITY_DETAILS_QUERY,
            uid=uid,
            id=community_id,
            skip=(page - 1) * pagesize,
            limit=pagesize,
        )
        if not rows:
            raise SceneCommunityNotFoundError("事项不存在")
        row = rows[0]
        return self._details_result(
            row["community"], row["items"], row["scene_count"], page, pagesize
        )

    async def _neo_overview(self, uid, category, keyword, sort, page, pagesize):
        rows = await self.neo4j.read_query(
            COMMUNITY_OVERVIEW_QUERY,
            uid=uid,
            category=category,
            keyword=keyword.lower(),
            sort=sort,
            skip=(page - 1) * pagesize,
            limit=pagesize,
        )
        row = rows[0]
        items = [dict(item["community"], scene_count=item["scene_count"]) for item in row["items"]]
        return dict(
            total=row["total"],
            items=items,
            page=dict(
                page=page,
                pagesize=pagesize,
                total=row["filtered_total"],
                hasnext=page * pagesize < row["filtered_total"],
            ),
        )
