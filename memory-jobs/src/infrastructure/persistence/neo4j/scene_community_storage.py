"""SceneSummary/SceneCommunity storage boundary with precise outbox events.

The caller owns and injects :class:`Neo4jManager`.  Model calls and batch
planning happen outside Neo4j transactions; only the final community upserts
and SceneSummary assignments share one transaction.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from neo4j.graph import Node, Relationship

from src.application.ports.scene_community import (
    OutboxEnqueueError,
    OutboxOperation,
    SceneCommunityOutbox,
    SceneCommunityStorage,
    SceneMutationIdentity,
    SceneNodeLabel,
    SceneOutboxEvent,
    SceneStorageOutboxError,
)
from src.application.ports.scene_summary import SceneSummaryStorage
from src.infrastructure.neo4j import Neo4jManager

SCENE_SUMMARY_CREATE_IF_ABSENT_WITH_IDENTITY = """
MERGE (s:SceneSummary {id: $summary.id, end_user_id: $summary.end_user_id})
ON CREATE SET s = $summary
RETURN elementId(s) AS element_id,
       toString(s.id) AS node_id
"""

SCENE_SUMMARY_IDENTITY = """
MATCH (s:SceneSummary {id: $scene_summary_id, end_user_id: $end_user_id})
RETURN elementId(s) AS element_id,
       toString(s.id) AS node_id
"""

SCENE_SUMMARY_SOURCE_IDS = """
MATCH (s:SceneSummary {id: $scene_summary_id, end_user_id: $end_user_id})
RETURN s.source_message_ids AS source_message_ids
"""

_PENDING_SCENE = """
s.community_eligibility = 'ELIGIBLE'
AND s.community_status = 'INACTIVE'
AND s.scene_community_id IS NULL
"""


def _utc_local_datetime(expression: str) -> str:
    return (
        f"CASE WHEN {expression} IS :: ZONED DATETIME NOT NULL "
        f"THEN localdatetime(datetime({{datetime: {expression}, timezone: 'UTC'}})) "
        f"ELSE {expression} END"
    )


SCENE_SUMMARY_PENDING_USERS = f"""
MATCH (s:SceneSummary)
WHERE {_PENDING_SCENE}
  AND s.end_user_id > $after_end_user_id
RETURN DISTINCT s.end_user_id AS end_user_id
ORDER BY end_user_id
LIMIT 200
"""

SCENE_SUMMARY_INACTIVE_COUNT = f"""
MATCH (s:SceneSummary {{end_user_id: $end_user_id}})
WHERE {_PENDING_SCENE}
RETURN count(s) AS inactive_count
"""

SCENE_SUMMARY_INACTIVE_BATCH = f"""
MATCH (s:SceneSummary {{end_user_id: $end_user_id}})
WHERE {_PENDING_SCENE}
WITH s
ORDER BY {_utc_local_datetime("s.created_at")} ASC, s.id ASC
LIMIT $batch_size
RETURN properties(s) AS scene_summary
"""

SCENE_COMMUNITY_CANDIDATES_ALL = """
MATCH (c:SceneCommunity {end_user_id: $end_user_id, category_l1: $category_l1})
RETURN properties(c) AS community, 0.0 AS similarity
ORDER BY c.updated_at DESC, c.id ASC
"""

SCENE_COMMUNITY_CANDIDATES_LIMITED = """
MATCH (c:SceneCommunity {end_user_id: $end_user_id, category_l1: $category_l1})
WITH c, coalesce(
    vector.similarity.cosine(c.summary_embedding, $summary_embedding), -1.0
) AS similarity
RETURN properties(c) AS community, similarity
ORDER BY similarity DESC, c.updated_at DESC, c.id ASC
LIMIT $candidate_limit
"""

SCENE_COMMUNITY_MEMBERS = """
MATCH (s:SceneSummary {end_user_id: $end_user_id, community_status: 'ACTIVE'})
WHERE s.scene_community_id IN $community_ids
RETURN s.scene_community_id AS scene_community_id,
       properties(s) AS scene_summary
ORDER BY s.created_at ASC, s.id ASC
"""

SCENE_COMMUNITY_UPSERT_BATCH = f"""
UNWIND $communities AS row
MERGE (c:SceneCommunity {{id: row.id, end_user_id: $end_user_id}})
ON CREATE SET c.created_at = row.created_at
WITH c, row, c.created_at AS original_created_at
SET c += row,
    c.created_at = {_utc_local_datetime("original_created_at")}
RETURN elementId(c) AS element_id,
       toString(c.id) AS node_id
ORDER BY node_id
"""

SCENE_SUMMARY_ASSIGN_BATCH = f"""
UNWIND $assignments AS row
MATCH (s:SceneSummary {{
    id: row.scene_summary_id,
    end_user_id: $end_user_id
}})
WHERE {_PENDING_SCENE}
MATCH (c:SceneCommunity {{id: row.scene_community_id, end_user_id: $end_user_id}})
SET s.scene_community_id = c.id,
    s.community_category_l1 = row.category_l1,
    s.community_status = 'ACTIVE',
    s.started_at = {_utc_local_datetime("s.started_at")},
    s.ended_at = {_utc_local_datetime("s.ended_at")},
    s.created_at = {_utc_local_datetime("s.created_at")},
    s.updated_at = row.updated_at
RETURN elementId(s) AS element_id,
       toString(s.id) AS node_id
ORDER BY node_id
"""

_SCENE_TIME_FIELDS = ("started_at", "ended_at", "created_at", "updated_at")


def _to_native(value: Any) -> Any:
    """Match the API client's recursive conversion before validating scene nodes."""
    if isinstance(value, (Node, Relationship)):
        return {key: _to_native(item) for key, item in value.items()}
    if hasattr(value, "to_native"):
        return value.to_native()
    if isinstance(value, dict):
        return {key: _to_native(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_native(item) for item in value]
    return value


def _local_datetime_properties(
    properties: dict[str, Any],
    *,
    fields: Sequence[str] = _SCENE_TIME_FIELDS,
    strict: bool = True,
) -> dict[str, Any]:
    """Store scene timestamps as UTC wall time without a Neo4j timezone."""
    normalized = dict(properties)
    for field in fields:
        value = normalized.get(field)
        if value is None:
            continue
        if not isinstance(value, datetime):
            if strict:
                raise TypeError(f"{field} must be a datetime")
            continue
        aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value
        normalized[field] = aware.astimezone(UTC).replace(tzinfo=None)
    return normalized


def _nonblank(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must not be blank")
    return value


def _parse_identities(
    rows: list[dict[str, Any]],
    *,
    label: SceneNodeLabel,
    expected_ids: set[str],
) -> list[SceneMutationIdentity]:
    identities: list[SceneMutationIdentity] = []
    node_ids: set[str] = set()
    element_ids: set[str] = set()
    for row in rows:
        node_id = str(row.get("node_id") or "")
        element_id = str(row.get("element_id") or "")
        if not node_id or not element_id:
            raise RuntimeError("Scene mutation returned a blank node identity")
        if node_id in node_ids or element_id in element_ids:
            raise RuntimeError("Scene mutation returned duplicate node identities")
        node_ids.add(node_id)
        element_ids.add(element_id)
        identities.append(SceneMutationIdentity(label, element_id, node_id))
    if node_ids != expected_ids:
        raise RuntimeError(
            f"Scene mutation identity mismatch: expected={sorted(expected_ids)!r}, "
            f"actual={sorted(node_ids)!r}"
        )
    return identities


def _tx_rows(tx: Any, query: str, **parameters: Any) -> list[dict[str, Any]]:
    statement = tx.run(query, **parameters)
    return [dict(record) for record in statement.data()]


class SceneStorage(SceneCommunityStorage, SceneSummaryStorage):
    """Custom graph writer/read boundary for the incremental scene pipeline."""

    def __init__(
        self,
        client: Neo4jManager,
        *,
        outbox_repository: SceneCommunityOutbox,
    ) -> None:
        self.client = client
        self.outbox_repository = outbox_repository

    def _read(self, query: str, **parameters: Any) -> list[dict[str, Any]]:
        # The API routes these reads to the writer, including the remaining
        # count immediately after commit. Keep this specific to scene storage.
        with self.client.session(access_mode="WRITE") as session:
            result = session.run(query, **parameters)
            rows = result.data()
            result.consume()
        return [_to_native(row) for row in rows]

    def _publish(self, identities: Sequence[SceneMutationIdentity]) -> None:
        if not identities:
            return
        # Keep identities in the same order as the event IDs in OutboxEnqueueError.
        ordered = sorted(identities, key=lambda item: (item.label.value, item.node_id))
        events = [
            SceneOutboxEvent(
                label=identity.label,
                node_id=identity.node_id,
                operation=OutboxOperation.UPSERT,
            )
            for identity in ordered
        ]
        try:
            self.outbox_repository.enqueue_many(events)
        except OutboxEnqueueError as exc:
            raise SceneStorageOutboxError(exc, ordered) from None

    def list_pending_user_ids(self, after_end_user_id: str) -> list[str]:
        rows = self._read(
            SCENE_SUMMARY_PENDING_USERS,
            after_end_user_id=after_end_user_id,
        )
        return [_nonblank(row["end_user_id"], "end_user_id") for row in rows]

    def count_inactive(self, end_user_id: str) -> int:
        rows = self._read(
            SCENE_SUMMARY_INACTIVE_COUNT,
            end_user_id=_nonblank(end_user_id, "end_user_id"),
        )
        return rows[0]["inactive_count"]

    def load_inactive_batch(
        self,
        end_user_id: str,
        batch_size: int,
    ) -> list[dict[str, Any]]:
        if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size <= 0:
            raise ValueError("batch_size must be a positive integer")
        rows = self._read(
            SCENE_SUMMARY_INACTIVE_BATCH,
            end_user_id=_nonblank(end_user_id, "end_user_id"),
            batch_size=batch_size,
        )
        return [
            _local_datetime_properties(dict(row["scene_summary"]), strict=False) for row in rows
        ]

    def load_candidate_communities(
        self,
        *,
        end_user_id: str,
        category_l1: str,
        summary_embedding: list[float],
        candidate_limit: int,
        compare_all: bool,
    ) -> list[dict[str, Any]]:
        if (
            not isinstance(candidate_limit, int)
            or isinstance(candidate_limit, bool)
            or candidate_limit <= 0
        ):
            raise ValueError("candidate_limit must be a positive integer")
        query = (
            SCENE_COMMUNITY_CANDIDATES_ALL if compare_all else SCENE_COMMUNITY_CANDIDATES_LIMITED
        )
        rows = self._read(
            query,
            end_user_id=_nonblank(end_user_id, "end_user_id"),
            category_l1=_nonblank(category_l1, "category_l1"),
            summary_embedding=summary_embedding,
            candidate_limit=candidate_limit,
        )
        return [
            {
                **_local_datetime_properties(dict(row["community"]), strict=False),
                "_similarity": float(row.get("similarity") or 0.0),
            }
            for row in rows
        ]

    def load_community_members(
        self,
        end_user_id: str,
        community_ids: Sequence[str],
    ) -> dict[str, list[dict[str, Any]]]:
        unique_ids = sorted({_nonblank(value, "community_id") for value in community_ids})
        grouped = {community_id: [] for community_id in unique_ids}
        if not unique_ids:
            return grouped
        rows = self._read(
            SCENE_COMMUNITY_MEMBERS,
            end_user_id=_nonblank(end_user_id, "end_user_id"),
            community_ids=unique_ids,
        )
        for row in rows:
            grouped[str(row["scene_community_id"])].append(
                _local_datetime_properties(dict(row["scene_summary"]), strict=False)
            )
        return grouped

    def commit_batch(
        self,
        *,
        end_user_id: str,
        communities: Sequence[dict[str, Any]],
        assignments: Sequence[dict[str, Any]],
    ) -> list[SceneMutationIdentity]:
        end_user_id = _nonblank(end_user_id, "end_user_id")
        community_ids = {_nonblank(row.get("id"), "community.id") for row in communities}
        community_categories = {
            str(row["id"]): _nonblank(row.get("category_l1"), "community.category_l1")
            for row in communities
        }
        scene_summary_ids = {
            _nonblank(row.get("scene_summary_id"), "assignment.scene_summary_id")
            for row in assignments
        }
        if len(community_ids) != len(communities):
            raise ValueError("communities must contain unique ids")
        if len(scene_summary_ids) != len(assignments):
            raise ValueError("assignments must contain unique SceneSummary ids")
        if not communities or not assignments:
            raise ValueError("a complete scene community batch cannot be empty")
        if any(row.get("end_user_id") != end_user_id for row in communities):
            raise ValueError("every community must belong to end_user_id")
        if any(row.get("scene_community_id") not in community_ids for row in assignments):
            raise ValueError("every assignment must target a community in this transaction")
        if any(
            row.get("category_l1") != community_categories.get(str(row.get("scene_community_id")))
            for row in assignments
        ):
            raise ValueError("assignment category must match its target community")

        def _commit(tx: Any) -> list[SceneMutationIdentity]:
            community_rows = _tx_rows(
                tx,
                SCENE_COMMUNITY_UPSERT_BATCH,
                end_user_id=end_user_id,
                communities=[_local_datetime_properties(row) for row in communities],
            )
            community_identities = _parse_identities(
                community_rows,
                label=SceneNodeLabel.SCENE_COMMUNITY,
                expected_ids=community_ids,
            )
            scene_rows = _tx_rows(
                tx,
                SCENE_SUMMARY_ASSIGN_BATCH,
                end_user_id=end_user_id,
                assignments=[
                    _local_datetime_properties(row, fields=("updated_at",)) for row in assignments
                ],
            )
            scene_identities = _parse_identities(
                scene_rows,
                label=SceneNodeLabel.SCENE_SUMMARY,
                expected_ids=scene_summary_ids,
            )
            return [*community_identities, *scene_identities]

        with self.client.session(access_mode="WRITE") as session:
            identities = session.execute_write(_commit)
        self._publish(identities)
        return identities

    def _validated_write(self, query, validator, **parameters):
        def execute(tx):
            return validator(_tx_rows(tx, query, **parameters))

        with self.client.session(access_mode="WRITE") as session:
            return session.execute_write(execute)

    def create_scene_summary_if_absent(
        self,
        summary: dict[str, Any],
    ) -> SceneMutationIdentity:
        scene_summary_id = _nonblank(summary.get("id"), "summary.id")
        _nonblank(summary.get("end_user_id"), "summary.end_user_id")
        identities = self._validated_write(
            SCENE_SUMMARY_CREATE_IF_ABSENT_WITH_IDENTITY,
            lambda rows: _parse_identities(
                rows,
                label=SceneNodeLabel.SCENE_SUMMARY,
                expected_ids={scene_summary_id},
            ),
            summary=_local_datetime_properties(summary),
        )
        self._publish(identities)
        return identities[0]

    def republish_scene_summary(
        self,
        scene_summary_id: str,
        end_user_id: str,
    ) -> None:
        scene_summary_id = _nonblank(scene_summary_id, "scene_summary_id")
        end_user_id = _nonblank(end_user_id, "end_user_id")
        rows = self._read(
            SCENE_SUMMARY_IDENTITY,
            scene_summary_id=scene_summary_id,
            end_user_id=end_user_id,
        )
        identities = _parse_identities(
            rows,
            label=SceneNodeLabel.SCENE_SUMMARY,
            expected_ids={scene_summary_id},
        )
        self._publish(identities)

    def get_scene_summary_source_ids(
        self,
        scene_summary_id: str,
        end_user_id: str,
    ) -> list[str] | None:
        rows = self._read(
            SCENE_SUMMARY_SOURCE_IDS,
            scene_summary_id=_nonblank(scene_summary_id, "scene_summary_id"),
            end_user_id=_nonblank(end_user_id, "end_user_id"),
        )
        if not rows:
            return None
        return list(rows[0].get("source_message_ids") or [])
