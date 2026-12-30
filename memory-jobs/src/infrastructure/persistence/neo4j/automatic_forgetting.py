"""Synchronous automatic forgetting and durable recovery at the graph boundary."""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from memory_storage_schema import MemoryNodeType
from neo4j import Query

from src.application.ports.automatic_forgetting import AutomaticForgettingGraph, PendingDeletion
from src.infrastructure.neo4j import Neo4jManager
from src.infrastructure.persistence.neo4j.automatic_forgetting_queries import (
    FORGET_AUXILIARY_CANDIDATES,
    FORGET_CORE_CANDIDATES,
    FORGET_COUNT_ACTIVE_NODES,
    FORGET_COUNT_AUXILIARY_ACTIVE_NODES,
    FORGET_DELETE_AND_JOURNAL,
    FORGET_ISO_DATETIME_PATTERN,
)

_PROTECTION_THRESHOLD = 10
_LABELS = (
    MemoryNodeType.STATEMENT,
    MemoryNodeType.CHUNK,
    MemoryNodeType.EXTRACTED_ENTITY,
    MemoryNodeType.MEMORY_SUMMARY,
    MemoryNodeType.DIALOGUE,
)


class Neo4jAutomaticForgetting(AutomaticForgettingGraph):
    def __init__(self, neo4j: Neo4jManager) -> None:
        self._neo4j = neo4j

    def _run(self, query: str, **params: Any) -> list[dict[str, Any]]:
        # Leader reads see the batches this task just committed.
        with self._neo4j.session(access_mode="WRITE") as session:
            return session.run(Query(query, timeout=60), **params).data()

    def active_core_count(self, user_id: str) -> int:
        return int(self._run(FORGET_COUNT_ACTIVE_NODES, end_user_id=user_id)[0]["cnt"])

    def active_auxiliary_count(self, user_id: str) -> int:
        return int(self._run(FORGET_COUNT_AUXILIARY_ACTIVE_NODES, end_user_id=user_id)[0]["cnt"])

    def total_active_count(self, user_id: str) -> int:
        return int(
            self._run(
                "MATCH (n {end_user_id: $uid}) WHERE n.delete_at IS NULL RETURN count(n) AS cnt",
                uid=user_id,
            )[0]["cnt"]
        )

    def core_candidates(
        self, user_id: str, limit: int, evaluated_at_ms: int, *, isolated: bool
    ) -> list[dict[str, Any]]:
        return self._run(
            FORGET_CORE_CANDIDATES,
            end_user_id=user_id,
            batch_size=limit,
            protection_threshold=_PROTECTION_THRESHOLD,
            evaluated_at_ms=evaluated_at_ms,
            isolated_only=isolated,
            iso_datetime_pattern=FORGET_ISO_DATETIME_PATTERN,
        )

    def auxiliary_candidates(self, user_id: str, limit: int) -> list[dict[str, Any]]:
        return self._run(
            FORGET_AUXILIARY_CANDIDATES,
            end_user_id=user_id,
            batch_size=limit,
            content_max_len=2000,
            iso_datetime_pattern=FORGET_ISO_DATETIME_PATTERN,
        )

    def soft_delete(
        self, user_id: str, candidates: list[dict[str, Any]], *, isolated: bool
    ) -> list[str]:
        # The graph mutation and its repair records commit in the same query.
        records = self._run(
            FORGET_DELETE_AND_JOURNAL,
            end_user_id=user_id,
            candidates=[
                {
                    "element_id": row["element_id"],
                    "event_id": str(uuid4()),
                    "content": row.get("content") or "",
                }
                for row in candidates
            ],
            now=datetime.now(UTC).isoformat(),
            supported_labels=[label.value for label in _LABELS],
            protection_threshold=_PROTECTION_THRESHOLD,
            require_isolated=isolated,
        )
        return [row["element_id"] for row in records]

    def recovery_users(self) -> Iterator[str]:
        after = ""
        while rows := self._run(
            """
            MATCH (p:AutomaticForgetPending)
            WHERE p.subject_id > $after
            RETURN DISTINCT p.subject_id AS uid ORDER BY uid LIMIT 200
            """,
            after=after,
        ):
            for row in rows:
                yield row["uid"]
            after = rows[-1]["uid"]

    def pending_deletions(self, user_id: str, limit: int) -> list[PendingDeletion]:
        rows = self._run(
            """
            MATCH (p:AutomaticForgetPending {subject_id: $uid})
            WITH p ORDER BY p.event_id LIMIT $limit
            OPTIONAL MATCH (n {end_user_id: $uid})
            WHERE elementId(n) = p.element_id AND toString(n.id) = p.node_id
              AND p.label IN labels(n)
            RETURN p.event_id AS event_id, p.element_id AS element_id,
                   p.node_id AS node_id, p.label AS label, p.content AS content,
                   toString(p.deleted_at) AS deleted_at,
                   coalesce(n.delete_at = p.deleted_at, false) AS still_deleted
            """,
            uid=user_id,
            limit=limit,
        )
        return [
            PendingDeletion(
                event_id=UUID(row["event_id"]),
                element_id=row["element_id"],
                node_id=row["node_id"],
                label=row["label"],
                deleted_at=datetime.fromisoformat(row["deleted_at"]),
                content=row["content"],
                still_deleted=row["still_deleted"],
            )
            for row in rows
        ]

    def acknowledge_deletions(self, user_id: str, event_ids: list[UUID]) -> None:
        self._run(
            """
            MATCH (p:AutomaticForgetPending {subject_id: $uid})
            WHERE p.event_id IN $event_ids
            DELETE p
            """,
            uid=user_id,
            event_ids=[str(event_id) for event_id in event_ids],
        )
