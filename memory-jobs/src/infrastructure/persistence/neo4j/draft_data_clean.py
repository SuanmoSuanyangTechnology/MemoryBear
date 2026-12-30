"""Synchronous Neo4j deletion and storage-outbox emission for draft cleanup.

Ports the API's ``delete_end_user_memory_nodes``: every node carrying the
end-user id is deleted in element-id batches, each batch validating its result
inside the managed write transaction. Projectable node identities get one
storage-outbox ``delete`` event after the batch committed, so Elasticsearch
drops the documents. After deletion, remaining nodes are verified to be zero
and any relationship still carrying the end-user id is removed.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from memory_storage_schema import MemoryNodeType

from src.application.ports.draft_data import DraftDataGraphCleaner
from src.application.ports.outbox.outbox_write import (
    OutboxEnqueueError,
    OutboxEventDraft,
    OutboxWriter,
)
from src.infrastructure.neo4j import Neo4jManager

logger = logging.getLogger(__name__)

DEFAULT_DELETE_BATCH_SIZE = 1000

END_USER_DELETE_BATCH_WITH_IDENTITIES = """
MATCH (n {end_user_id: $end_user_id})
WITH n, [
    label IN $supported_labels
    WHERE label IN labels(n)
] AS memory_labels,
     elementId(n) AS element_id
ORDER BY element_id
LIMIT $batch_size
WITH n,
     element_id,
     CASE
         WHEN size(memory_labels) = 1
              AND n.id IS NOT NULL
              AND trim(toString(n.id)) <> ''
         THEN toString(n.id)
         ELSE null
     END AS node_id,
     CASE
         WHEN size(memory_labels) = 1
              AND n.id IS NOT NULL
              AND trim(toString(n.id)) <> ''
         THEN head(memory_labels)
         ELSE null
     END AS label,
     size(memory_labels) = 1
         AND n.id IS NOT NULL
         AND trim(toString(n.id)) <> '' AS projectable
DETACH DELETE n
RETURN element_id, node_id, label, projectable
ORDER BY element_id
"""

END_USER_DELETE_REMAINING_COUNT = """
MATCH (n {end_user_id: $end_user_id})
RETURN count(n) AS remaining_nodes
"""

DELETE_END_USER_DANGLING_RELATIONSHIPS = """
MATCH ()-[r]->()
WHERE r.end_user_id = $end_user_id
DELETE r
RETURN count(r) AS deleted_relationships
"""


@dataclass(frozen=True, slots=True)
class DeletedEndUserNodeIdentity:
    element_id: str
    node_id: str
    label: MemoryNodeType


@dataclass(frozen=True, slots=True)
class _DeletedEndUserBatch:
    deleted_count: int
    affected_nodes: tuple[DeletedEndUserNodeIdentity, ...]
    element_ids: frozenset[str]
    identities: frozenset[tuple[MemoryNodeType, str]]


def _parse_deleted_batch(
    rows: list[dict[str, Any]],
    *,
    batch_size: int,
    seen_element_ids: set[str] | frozenset[str],
    seen_identities: (
        set[tuple[MemoryNodeType, str]] | frozenset[tuple[MemoryNodeType, str]]
    ),
) -> _DeletedEndUserBatch:
    """Validate all deleted rows and project only supported node identities."""

    if len(rows) > batch_size:
        raise RuntimeError("End-user delete returned more nodes than its batch size")

    affected: list[DeletedEndUserNodeIdentity] = []
    element_ids: set[str] = set()
    identities: set[tuple[MemoryNodeType, str]] = set()
    for row in rows:
        element_id = str(row.get("element_id") or "")
        if not element_id:
            raise RuntimeError("End-user delete returned a blank element ID")
        if element_id in element_ids or element_id in seen_element_ids:
            raise RuntimeError("End-user delete returned duplicate element IDs")
        element_ids.add(element_id)

        projectable = row.get("projectable")
        if not isinstance(projectable, bool):
            raise RuntimeError("End-user delete returned an invalid projection marker")
        if not projectable:
            if row.get("node_id") is not None or row.get("label") is not None:
                raise RuntimeError(
                    "End-user delete returned identity fields for an unprojectable node"
                )
            continue

        node_id = str(row.get("node_id") or "")
        if not node_id:
            raise RuntimeError("End-user delete returned a blank business ID")
        try:
            label = MemoryNodeType(row.get("label"))
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                "End-user delete returned an unsupported node label"
            ) from exc

        identity = (label, node_id)
        if identity in identities or identity in seen_identities:
            raise RuntimeError("End-user delete returned duplicate node identities")
        identities.add(identity)
        affected.append(
            DeletedEndUserNodeIdentity(
                element_id=element_id,
                node_id=node_id,
                label=label,
            )
        )

    return _DeletedEndUserBatch(
        deleted_count=len(rows),
        affected_nodes=tuple(affected),
        element_ids=frozenset(element_ids),
        identities=frozenset(identities),
    )


class Neo4jDraftDataGraphCleaner(DraftDataGraphCleaner):
    def __init__(self, neo4j: Neo4jManager, outbox: OutboxWriter) -> None:
        self._neo4j = neo4j
        self._outbox = outbox

    def _run_write(self, query: str, **parameters: Any) -> list[dict[str, Any]]:
        with self._neo4j.session(access_mode="WRITE") as session:
            return session.execute_write(
                lambda tx: tx.run(query, **parameters).data()
            )

    def _delete_batch(
        self,
        end_user_id: str,
        *,
        batch_size: int,
        supported_labels: list[str],
        seen_element_ids: frozenset[str],
        seen_identities: frozenset[tuple[MemoryNodeType, str]],
    ) -> _DeletedEndUserBatch:
        def execute(tx: Any) -> _DeletedEndUserBatch:
            rows = tx.run(
                END_USER_DELETE_BATCH_WITH_IDENTITIES,
                end_user_id=end_user_id,
                batch_size=batch_size,
                supported_labels=supported_labels,
            ).data()
            # Validation runs inside the managed transaction so an invalid
            # result rolls the batch back instead of committing it.
            return _parse_deleted_batch(
                rows,
                batch_size=batch_size,
                seen_element_ids=seen_element_ids,
                seen_identities=seen_identities,
            )

        with self._neo4j.session(access_mode="WRITE") as session:
            return session.execute_write(execute)

    def delete_end_user_nodes(
        self,
        end_user_id: str,
        *,
        batch_size: int = DEFAULT_DELETE_BATCH_SIZE,
        ensure_lock: Callable[[], None] | None = None,
    ) -> int:
        if not isinstance(end_user_id, str) or not end_user_id.strip():
            raise ValueError("end_user_id must not be blank")
        if (
            not isinstance(batch_size, int)
            or isinstance(batch_size, bool)
            or batch_size <= 0
        ):
            raise ValueError("batch_size must be a positive integer")

        deleted_count = 0
        seen_element_ids: set[str] = set()
        seen_identities: set[tuple[MemoryNodeType, str]] = set()
        supported_labels = [label.value for label in MemoryNodeType]
        while True:
            if ensure_lock is not None:
                ensure_lock()
            batch = self._delete_batch(
                end_user_id,
                batch_size=batch_size,
                supported_labels=supported_labels,
                seen_element_ids=frozenset(seen_element_ids),
                seen_identities=frozenset(seen_identities),
            )
            # Re-check after the batch committed: a lease lost while the
            # transaction was running must stop enqueueing outbox events.
            if ensure_lock is not None:
                ensure_lock()
            seen_element_ids.update(batch.element_ids)
            seen_identities.update(batch.identities)
            if batch.deleted_count == 0:
                break

            deleted_count += batch.deleted_count
            affected = list(batch.affected_nodes)
            if not affected:
                continue

            drafts = [
                OutboxEventDraft(
                    id=uuid.uuid4(),
                    label=node.label.value,
                    node_id=node.node_id,
                    operation="delete",
                )
                for node in affected
            ]
            try:
                self._outbox.enqueue(drafts)
            except Exception as exc:
                logger.exception(
                    "draft data clean outbox enqueue failed events=%s end_user_id=%s",
                    len(drafts),
                    end_user_id,
                )
                raise OutboxEnqueueError(
                    [draft.id for draft in drafts], type(exc).__name__
                ) from None

        if ensure_lock is not None:
            ensure_lock()
        remaining_rows = self._run_write(
            END_USER_DELETE_REMAINING_COUNT, end_user_id=end_user_id
        )
        remaining = (
            int(remaining_rows[0].get("remaining_nodes", 0) or 0)
            if remaining_rows
            else 0
        )
        if remaining != 0:
            logger.error(
                "End-user graph changed during deletion: "
                "remaining_nodes=%s end_user_id=%s",
                remaining,
                end_user_id,
            )
            raise RuntimeError(
                "End-user graph changed during deletion; memory nodes remain"
            )

        # DETACH DELETE removes relationships attached to deleted nodes. Keep
        # legacy cleanup semantics for any relationship carrying this user ID
        # whose endpoints did not belong to the deleted node set.
        if ensure_lock is not None:
            ensure_lock()
        self._run_write(
            DELETE_END_USER_DANGLING_RELATIONSHIPS, end_user_id=end_user_id
        )
        return deleted_count


__all__ = [
    "DEFAULT_DELETE_BATCH_SIZE",
    "DeletedEndUserNodeIdentity",
    "Neo4jDraftDataGraphCleaner",
]
