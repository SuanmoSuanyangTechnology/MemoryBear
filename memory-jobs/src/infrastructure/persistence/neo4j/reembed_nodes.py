"""Synchronous Neo4j adapter for graph node re-embedding.

Ports the API's ``reembedding_engine.inventory`` and the Neo4j scan/update
primitives (``neo4j/client.py`` + ``scan_compiler.py``) to the blocking
``Neo4jManager``. Cursor tokens keep the API's ``<mode>:<id>`` format, so a job
started by the API resumes here from the same Redis cursor.

Writes go to the authoritative graph and enqueue the matching storage-outbox
``upsert`` events in one batch — the same contract the API's ``WriteRouter``
uses to make Elasticsearch project the new vectors.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from typing import Any

from memory_storage_schema import MemoryNodeType

from src.application.ports.outbox.outbox_write import (
    OutboxEnqueueError,
    OutboxEventDraft,
    OutboxWriteError,
    OutboxWriter,
)
from src.application.ports.reembed import (
    INVENTORY_CHUNK_SIZE,
    REEMBED_TARGETS,
    SCAN_PAGE_SIZE,
    ReembedNodeStore,
    ReembedTarget,
)
from src.infrastructure.neo4j import Neo4jManager

logger = logging.getLogger(__name__)

_ID_PROPERTY = "id"
_NATIVE_MODE = "n"
_STRING_MODE = "s"
_MODES = frozenset({_NATIVE_MODE, _STRING_MODE})
_MAX_SCAN_PAGE_SIZE = 5_000

_INVENTORY_QUERY = """
MATCH (n:`{label}`)
WHERE n.end_user_id IN $end_user_ids
  AND n.id IS NOT NULL
  AND n.delete_at IS NULL
  AND n.`{text_field}` IS NOT NULL
  AND trim(n.`{text_field}`) <> ''
RETURN n.end_user_id AS end_user_id, count(n) AS total
"""

_PREFLIGHT_QUERY = """
MATCH (n:`{label}`)
WHERE (n.end_user_id = $end_user_id) AND (n.delete_at IS NULL) AND n.id IS NOT NULL
RETURN count(n) AS total,
       count(CASE
           WHEN n.{id_property} = toString(n.{id_property}) THEN 1
       END) AS string_ids,
       count(DISTINCT toString(n.{id_property})) AS distinct_ids
"""

_PAGE_QUERY = """
MATCH (n:`{label}`)
WHERE (n.end_user_id = $end_user_id) AND (n.delete_at IS NULL) AND n.id IS NOT NULL
{cursor_clause}
WITH n, {comparison} AS cursor
ORDER BY cursor
LIMIT $limit
RETURN n.`{id_property}` AS id, n.`{text_field}` AS `{text_field}`, cursor
"""


def _escape_identifier(identifier: str) -> str:
    return identifier.replace("`", "``")


def _decode_scan_cursor(cursor: str | None) -> tuple[bool, str | None]:
    if cursor is None:
        return False, None
    mode, separator, value = cursor.partition(":")
    if mode not in _MODES or not separator or not value:
        raise ValueError(f"invalid scan cursor: {cursor!r}")
    return mode == _NATIVE_MODE, value


def _encode_scan_cursor(native: bool, value: str) -> str:
    return f"{_NATIVE_MODE if native else _STRING_MODE}:{value}"


def _chunks(values: Sequence[str]) -> list[list[str]]:
    return [
        list(values[start : start + INVENTORY_CHUNK_SIZE])
        for start in range(0, len(values), INVENTORY_CHUNK_SIZE)
    ]


class Neo4jReembedNodeStore(ReembedNodeStore):
    def __init__(
        self,
        client: Neo4jManager,
        outbox: OutboxWriter,
    ) -> None:
        self._client = client
        self._outbox = outbox

    # --------------------------------------------------------------- inventory

    def inventory_end_users(
        self, end_user_ids: Sequence[str]
    ) -> dict[str, int]:
        if not end_user_ids:
            return {}
        counts: dict[str, int] = {}
        for target in REEMBED_TARGETS:
            query = _INVENTORY_QUERY.format(
                label=_escape_identifier(target.label.value),
                text_field=_escape_identifier(target.text_field),
            )
            for chunk in _chunks(list(end_user_ids)):
                rows = self._client.execute_query(query, end_user_ids=chunk)
                for row in rows or []:
                    end_user_id = row.get("end_user_id")
                    total = int(row.get("total", 0) or 0)
                    if end_user_id is None or total <= 0:
                        continue
                    counts[str(end_user_id)] = counts.get(str(end_user_id), 0) + total
        logger.info(
            "[MemoryReembed] inventory done: end_users=%s with_nodes=%s nodes=%s",
            len(end_user_ids),
            len(counts),
            sum(counts.values()),
        )
        return counts

    # -------------------------------------------------------------------- scan

    def scan_nodes(
        self,
        target: ReembedTarget,
        *,
        end_user_id: str,
        cursor: str | None = None,
        limit: int = SCAN_PAGE_SIZE,
    ) -> tuple[list[dict[str, Any]], str | None]:
        if not 1 <= limit <= _MAX_SCAN_PAGE_SIZE:
            raise ValueError(
                f"scan limit must be between 1 and {_MAX_SCAN_PAGE_SIZE}"
            )
        label = _escape_identifier(target.label.value)
        text_field = _escape_identifier(target.text_field)
        native, value = _decode_scan_cursor(cursor)
        if value is None:
            preflight = _PREFLIGHT_QUERY.format(
                label=label, id_property=_ID_PROPERTY
            )
            rows = self._client.execute_query(
                preflight,
                end_user_id=end_user_id,
            )
            row = rows[0] if rows else {}
            total = int(row.get("total", 0) or 0)
            string_ids = int(row.get("string_ids", 0) or 0)
            distinct_ids = int(row.get("distinct_ids", 0) or 0)
            if distinct_ids != total:
                raise RuntimeError(
                    f"{target.label.value} scan scope has duplicate "
                    f"{_ID_PROPERTY} values: total={total} distinct={distinct_ids}"
                )
            native = string_ids == total

        comparison = (
            f"n.`{_ID_PROPERTY}`"
            if native
            else f"toString(n.`{_ID_PROPERTY}`)"
        )
        cursor_clause = (
            f"  AND {comparison} > $cursor" if value is not None else ""
        )
        query = _PAGE_QUERY.format(
            label=label,
            id_property=_ID_PROPERTY,
            text_field=text_field,
            cursor_clause=cursor_clause,
            comparison=comparison,
        )
        parameters: dict[str, Any] = {
            "end_user_id": end_user_id,
            "limit": limit,
        }
        if value is not None:
            parameters["cursor"] = value
        records = self._client.execute_query(query, **parameters)
        nodes: list[dict[str, Any]] = []
        last_cursor: Any = None
        for record in records or []:
            if record.get("id") is None:
                continue
            nodes.append(
                {
                    "id": record.get("id"),
                    target.text_field: record.get(target.text_field),
                }
            )
            last_cursor = record.get("cursor")
        if len(records or []) < limit:
            return nodes, None
        if last_cursor is None:
            raise RuntimeError(
                f"{target.label.value} scan returned a full page without a cursor"
            )
        return nodes, _encode_scan_cursor(native, str(last_cursor))

    # ------------------------------------------------------------------- write

    def update_node_embeddings(
        self,
        label: MemoryNodeType,
        vector_field: str,
        updates: Sequence[tuple[str, Sequence[float]]],
    ) -> int:
        deduped: dict[str, list[float]] = {}
        for node_id, vector in updates:
            deduped[str(node_id)] = list(vector)
        if not deduped:
            return 0
        rows = [
            {"id": node_id, "properties": {vector_field: vector}}
            for node_id, vector in deduped.items()
        ]
        query = f"""
        UNWIND $rows AS row
        MATCH (n:`{_escape_identifier(label.value)}` {{id: row.id}})
        SET n += row.properties
        RETURN collect(n.id) AS updated_ids
        """
        with self._client.session(access_mode="WRITE") as session:
            records = session.execute_write(
                lambda tx: tx.run(query, rows=rows).data()
            )
        raw_ids = records[0].get("updated_ids") if records else None
        ids = [str(node_id) for node_id in (raw_ids or [])]
        if len(ids) != len(set(ids)):
            # The API's WriteRouter rejects a result whose affected count does
            # not equal the distinct id count.
            raise ValueError(
                "Storage write result must include one unique id per affected node"
            )
        if ids:
            # API parity: ``OutboxEventInput.node_id`` rejects blank ids before
            # the batch is enqueued.
            if any(not node_id.strip() for node_id in ids):
                raise OutboxWriteError("node_id must not be blank")
            drafts = [
                OutboxEventDraft(
                    id=uuid.uuid4(),
                    label=label.value,
                    node_id=node_id,
                    operation="upsert",
                )
                for node_id in ids
            ]
            try:
                self._outbox.enqueue(drafts)
            except Exception as exc:
                logger.exception(
                    "reembed outbox enqueue failed events=%s", len(drafts)
                )
                raise OutboxEnqueueError(
                    [draft.id for draft in drafts], type(exc).__name__
                ) from None
        return len(ids)


__all__ = ["Neo4jReembedNodeStore"]
