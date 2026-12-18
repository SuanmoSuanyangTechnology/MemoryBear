"""Transactional Neo4j writer for extracted memory graphs.

Port of the API's ``app/core/memory/storage/provider/neo4j/graph_writer.py`` to
this service's blocking driver. Differences from the original are deliberate:

* a graph commit retries a lock cycle like the API's ``WritePipeline._store``
  (3 attempts, linear 1s/2s backoff); summary commits use one managed
  transaction like ``save_memory_summaries`` (the driver handles transient
  retries);
* a ``null`` identity means the statement changed nothing — those ids are dropped
  instead of projected, so no ``UPSERT`` is published for an unchanged node;
* ``session.execute_write`` returns one managed transaction, and the caller
  enqueues outbox events only after it commits.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Mapping, Sequence
from typing import Any

from memory_storage_schema.labels import MemoryNodeType
from neo4j import Driver

from src.domain.shared.clock import as_utc_aware, to_iso_z
from src.domain.write.graph.models import (
    DialogueWriteState,
    GraphWriteResult,
    MemoryGraphWriteCommand,
    MemorySummaryNode,
)
from src.infrastructure.persistence.neo4j import graph_write_queries as queries
from src.infrastructure.persistence.neo4j.deadlock import is_deadlock

#: API parity: ``WritePipeline._store`` retries a deadlocked graph commit three
#: attempts in total with ``sleep(1 * (attempt + 1))`` -> 1s, then 2s.
MAX_GRAPH_WRITE_ATTEMPTS = 3
GRAPH_WRITE_DEADLOCK_BACKOFF_SECONDS = 1.0

logger = logging.getLogger(__name__)

#: Names that must resolve to a single node per ``end_user_id``. A fresh
#: extraction would otherwise create a second "用户"/"AI助手" node on every run.
SPECIAL_ENTITY_NAMES = (
    "用户",
    "我",
    "user",
    "i",
    "ai助手",
    "助手",
    "ai assistant",
    "assistant",
)


def _dialogue_state(row: Mapping[str, Any]) -> DialogueWriteState:
    """Read the pre-write Dialogue state out of a saved row.

    ``.get`` keeps compatibility with results that predate the ``prev_*``
    columns; non-string modes/emotions and non-numeric or NaN scores become None.
    """

    write_mode = row.get("prev_write_mode")
    emotion = row.get("prev_emotion")
    score = row.get("prev_emotion_score")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or math.isnan(score):
        score = None
    return DialogueWriteState(
        prev_write_mode=write_mode if isinstance(write_mode, str) else None,
        prev_emotion=emotion if isinstance(emotion, str) else None,
        prev_emotion_score=float(score) if score is not None else None,
    )


def _uuid(value: Any) -> str | None:
    """A statement row's identity, or None when it changed nothing."""

    return None if value is None else str(value)


def _reuse_special_entity_ids(
    driver: Driver,
    command: MemoryGraphWriteCommand,
) -> None:
    """Point special entities at the ids already stored for this end user.

    Repairs the entity nodes *and* every edge endpoint in the command, so the
    transaction does not create a parallel "用户" node plus dangling edges.
    """

    entity_nodes = command.entity_nodes
    if not entity_nodes:
        return
    end_user_id = entity_nodes[0].end_user_id
    if not end_user_id:
        return

    try:
        with driver.session() as session:
            existing = session.run(
                queries.SPECIAL_ENTITY_QUERY,
                end_user_id=end_user_id,
                names=list(SPECIAL_ENTITY_NAMES),
            ).data()
    except Exception as exc:  # noqa: BLE001 - id reuse is an optimisation
        logger.warning("special entity id lookup failed (write continues): %s", exc)
        return

    existing_ids: dict[str, str] = {}
    for record in existing or []:
        name = (record.get("name") or "").strip().lower()
        if name and record.get("id"):
            existing_ids[name] = record["id"]
    if not existing_ids:
        return

    for entity in entity_nodes:
        name = (entity.name or "").strip().lower()
        new_id = existing_ids.get(name)
        if not new_id or new_id == entity.id:
            continue
        old_id = entity.id
        entity.id = new_id
        for edge in command.statement_entity_edges:
            if edge.target == old_id:
                edge.target = new_id
            if edge.source == old_id:
                edge.source = new_id
        for edge in command.entity_edges:
            if edge.source == old_id:
                edge.source = new_id
            if edge.target == old_id:
                edge.target = new_id
        logger.info(
            "special entity id reused: name=%s %s -> %s",
            entity.name,
            old_id[:8],
            new_id[:8],
        )


def _save_all_in_transaction(tx: Any, command: MemoryGraphWriteCommand) -> dict[str, Any]:
    """Run every node and edge write in one transaction, in dependency order."""

    results: dict[str, Any] = {}

    if command.dialogue_nodes:
        rows = tx.run(
            queries.DIALOGUE_NODE_SAVE,
            dialogues=[node.model_dump() for node in command.dialogue_nodes],
        )
        dialogue_ids: list[str] = []
        states: dict[str, DialogueWriteState] = {}
        for record in rows:
            node_id = _uuid(record["uuid"])
            if node_id is None:
                continue
            dialogue_ids.append(node_id)
            # A repeated id inside one batch keeps the first row: later rows see
            # state this transaction already wrote.
            states.setdefault(node_id, _dialogue_state(record))
        results["dialogues"] = dialogue_ids
        results["dialogue_states"] = states

    if command.chunk_nodes:
        rows = tx.run(
            queries.CHUNK_NODE_SAVE,
            chunks=[node.model_dump() for node in command.chunk_nodes],
        )
        results["chunks"] = [i for i in (_uuid(r["uuid"]) for r in rows) if i]

    if command.perceptual_nodes:
        payload = []
        for node in command.perceptual_nodes:
            data = node.model_dump()
            created_at = data.get("created_at")
            if created_at is not None:
                # Neo4j stores an instant; keep the API's naive-UTC convention.
                aware = as_utc_aware(created_at)
                data["created_at"] = aware.replace(tzinfo=None) if aware else created_at
            payload.append(data)
        rows = tx.run(queries.PERCEPTUAL_NODE_SAVE, perceptuals=payload)
        results["perceptuals"] = [i for i in (_uuid(r["uuid"]) for r in rows) if i]

    if command.statement_nodes:
        rows = tx.run(
            queries.STATEMENT_NODE_SAVE,
            statements=[node.model_dump() for node in command.statement_nodes],
        )
        results["statements"] = [i for i in (_uuid(r["uuid"]) for r in rows) if i]

    if command.entity_nodes:
        rows = tx.run(
            queries.EXTRACTED_ENTITY_NODE_SAVE,
            entities=[node.model_dump() for node in command.entity_nodes],
        )
        results["entities"] = [i for i in (_uuid(r["uuid"]) for r in rows) if i]

    if command.entity_edges:
        payload = [
            {
                "source_id": edge.source,
                "target_id": edge.target,
                "predicate": edge.relation_type,
                "predicate_id": edge.relation_type_id,
                "predicate_surface": edge.relation_type_surface,
                "predicate_description": edge.relation_type_description,
                "statement_id": edge.source_statement_id,
                "value": edge.relation_value,
                "statement": edge.statement,
                "valid_at": to_iso_z(edge.valid_at),
                "invalid_at": to_iso_z(edge.invalid_at),
                "created_at": edge.created_at,
                "run_id": edge.run_id,
                "end_user_id": edge.end_user_id,
            }
            for edge in command.entity_edges
        ]
        rows = tx.run(queries.ENTITY_RELATIONSHIP_SAVE, relationships=payload)
        results["entity_relationships"] = [
            i for i in (_uuid(r["uuid"]) for r in rows) if i
        ]

    if command.statement_chunk_edges:
        payload = [
            {
                "id": edge.id,
                "source": edge.source,
                "target": edge.target,
                "created_at": edge.created_at,
                "run_id": edge.run_id,
                "end_user_id": edge.end_user_id,
            }
            for edge in command.statement_chunk_edges
        ]
        rows = tx.run(
            queries.CHUNK_STATEMENT_EDGE_SAVE, chunk_statement_edges=payload
        )
        results["statement_chunk_edges"] = [
            i for i in (_uuid(r["uuid"]) for r in rows) if i
        ]

    if command.statement_entity_edges:
        payload = [
            {
                "source": edge.source,
                "target": edge.target,
                "created_at": edge.created_at,
                "run_id": edge.run_id,
                "end_user_id": edge.end_user_id,
                "connect_strength": edge.connect_strength,
            }
            for edge in command.statement_entity_edges
        ]
        rows = tx.run(queries.STATEMENT_ENTITY_EDGE_SAVE, relationships=payload)
        results["statement_entity_edges"] = [
            i for i in (_uuid(r["uuid"]) for r in rows) if i
        ]

    if command.perceptual_edges:
        # ``PerceptualEdge`` carries two meanings; ``source_type`` picks the
        # Cypher because the endpoint labels differ.
        chunk_payload: list[dict[str, Any]] = []
        entity_payload: list[dict[str, Any]] = []
        for edge in command.perceptual_edges:
            base = {
                "perceptual_id": edge.target,
                "end_user_id": edge.end_user_id,
                "run_id": edge.run_id,
                "created_at": edge.created_at,
                "perceptual_type": edge.perceptual_type,
                "perceptual_type_id": edge.perceptual_type_id,
            }
            if (edge.source_type or "entity") == "chunk":
                chunk_payload.append({**base, "chunk_id": edge.source})
            else:
                entity_payload.append({**base, "entity_id": edge.source})

        if entity_payload:
            rows = tx.run(queries.PERCEPTUAL_ENTITY_EDGE_SAVE, edges=entity_payload)
            results["perceptual_entity_edges"] = [
                i for i in (_uuid(r["uuid"]) for r in rows) if i
            ]
        if chunk_payload:
            rows = tx.run(queries.PERCEPTUAL_CHUNK_EDGE_SAVE, edges=chunk_payload)
            results["perceptual_chunk_edges"] = [
                i for i in (_uuid(r["uuid"]) for r in rows) if i
            ]

    if command.assistant_original_nodes:
        rows = tx.run(
            queries.ASSISTANT_ORIGINAL_NODE_SAVE,
            originals=[node.model_dump() for node in command.assistant_original_nodes],
        )
        results["assistant_originals"] = [
            i for i in (_uuid(r["uuid"]) for r in rows) if i
        ]

    if command.assistant_pruned_nodes:
        rows = tx.run(
            queries.ASSISTANT_PRUNED_NODE_SAVE,
            pruneds=[node.model_dump() for node in command.assistant_pruned_nodes],
        )
        results["assistant_pruneds"] = [
            i for i in (_uuid(r["uuid"]) for r in rows) if i
        ]

    if command.assistant_pruned_edges:
        payload = [
            {
                "source": edge.source,
                "target": edge.target,
                "pair_id": edge.pair_id,
                "end_user_id": edge.end_user_id,
                "run_id": edge.run_id,
                "created_at": edge.created_at,
            }
            for edge in command.assistant_pruned_edges
        ]
        rows = tx.run(queries.ASSISTANT_PRUNED_EDGE_SAVE, edges=payload)
        results["assistant_pruned_edges"] = [
            i for i in (_uuid(r["uuid"]) for r in rows) if i
        ]

    if command.conversation_nodes:
        payload = [
            {
                "id": node.id,
                "name": node.name,
                "end_user_id": node.end_user_id,
                "conversation_id": node.conversation_id,
                "run_id": node.run_id,
                "created_at": node.created_at,
            }
            for node in command.conversation_nodes
        ]
        rows = tx.run(queries.CONVERSATION_NODE_SAVE, conversations=payload)
        results["conversation_nodes"] = [
            i for i in (_uuid(r["uuid"]) for r in rows) if i
        ]

    if command.assistant_conversation_edges:
        payload = [
            {
                "source": edge.source,
                "target": edge.target,
                "end_user_id": edge.end_user_id,
                "run_id": edge.run_id,
                "created_at": edge.created_at,
            }
            for edge in command.assistant_conversation_edges
        ]
        rows = tx.run(queries.ASSISTANT_CONVERSATION_EDGE_SAVE, edges=payload)
        results["assistant_conversation_edges"] = [
            i for i in (_uuid(r["uuid"]) for r in rows) if i
        ]

    if command.user_source_nodes:
        payload = []
        for node in command.user_source_nodes:
            data = node.model_dump()
            created_at = data.get("created_at")
            if created_at is not None:
                aware = as_utc_aware(created_at)
                data["created_at"] = aware.replace(tzinfo=None) if aware else created_at
            payload.append(data)
        rows = tx.run(queries.USER_SOURCE_NODE_SAVE, nodes=payload)
        results["user_source_nodes"] = [
            i for i in (_uuid(r["uuid"]) for r in rows) if i
        ]

    if command.user_source_edges:
        payload = [
            {
                "id": edge.id,
                "source": edge.source,
                "target": edge.target,
                "end_user_id": edge.end_user_id,
                "run_id": edge.run_id,
                "created_at": edge.created_at,
            }
            for edge in command.user_source_edges
        ]
        rows = tx.run(queries.USER_SOURCE_ENTITY_EDGE_SAVE, edges=payload)
        results["user_source_edges"] = [
            i for i in (_uuid(r["uuid"]) for r in rows) if i
        ]

    return results


#: Result key -> node label. Every key here is a node; the remaining result keys
#: are relationships and are only counted.
_NODE_RESULT_LABELS: dict[str, MemoryNodeType] = {
    "dialogues": MemoryNodeType.DIALOGUE,
    "chunks": MemoryNodeType.CHUNK,
    "statements": MemoryNodeType.STATEMENT,
    "entities": MemoryNodeType.EXTRACTED_ENTITY,
    "perceptuals": MemoryNodeType.PERCEPTUAL,
    "assistant_originals": MemoryNodeType.ASSISTANT_ORIGINAL,
    "assistant_pruneds": MemoryNodeType.ASSISTANT_PRUNED,
    "conversation_nodes": MemoryNodeType.CONVERSATION,
    "user_source_nodes": MemoryNodeType.USER_SOURCE,
}


def _commit_with_retry(driver: Driver, work: Any) -> Any:
    """Run one graph commit with the API's deadlock retry and 1s/2s backoff."""

    for attempt in range(MAX_GRAPH_WRITE_ATTEMPTS):
        try:
            with driver.session() as session:
                return session.execute_write(work)
        except Exception as exc:  # noqa: BLE001 - re-raised when not a deadlock
            if not is_deadlock(exc) or attempt == MAX_GRAPH_WRITE_ATTEMPTS - 1:
                raise
            time.sleep(GRAPH_WRITE_DEADLOCK_BACKOFF_SECONDS * (attempt + 1))
    raise RuntimeError("unreachable: MAX_GRAPH_WRITE_ATTEMPTS must be positive")


def _commit_once(driver: Driver, work: Any) -> Any:
    """Run one managed summary transaction (no extra outer retry, API parity)."""

    with driver.session() as session:
        return session.execute_write(work)


def write_memory_graph(
    driver: Driver,
    command: MemoryGraphWriteCommand,
) -> GraphWriteResult:
    """Commit one extracted memory graph and report what actually changed."""

    _reuse_special_entity_ids(driver, command)

    results = _commit_with_retry(
        driver, lambda tx: _save_all_in_transaction(tx, command)
    )
    dialogue_states = results.pop("dialogue_states", {})

    node_ids = {
        label.value: list(results.get(key, []))
        for key, label in _NODE_RESULT_LABELS.items()
        if results.get(key)
    }
    relationship_count = sum(
        len(value)
        for key, value in results.items()
        if key not in _NODE_RESULT_LABELS and isinstance(value, Sequence)
    )

    logger.info(
        "memory graph committed: nodes=%s relationships=%s",
        {label: len(ids) for label, ids in node_ids.items()},
        relationship_count,
    )
    return GraphWriteResult(
        node_ids=node_ids,
        relationship_count=relationship_count,
        dialogue_states=dialogue_states,
    )


def write_memory_summaries(
    driver: Driver,
    summaries: Sequence[MemorySummaryNode],
) -> GraphWriteResult:
    """Commit summary nodes and their derived-statement edges atomically."""

    if not summaries:
        return GraphWriteResult()

    def _save(tx: Any) -> tuple[list[str], list[str]]:
        rows = tx.run(
            queries.MEMORY_SUMMARY_NODE_SAVE,
            summaries=[summary.model_dump() for summary in summaries],
        )
        summary_ids = [i for i in (_uuid(r["uuid"]) for r in rows) if i]

        edge_payload = [
            {
                "summary_id": summary.id,
                "chunk_id": chunk_id,
                "end_user_id": summary.end_user_id,
                "run_id": summary.run_id,
                "created_at": summary.created_at,
            }
            for summary in summaries
            for chunk_id in summary.chunk_ids
        ]
        relationship_ids: list[str] = []
        if edge_payload:
            rows = tx.run(
                queries.MEMORY_SUMMARY_STATEMENT_EDGE_SAVE, edges=edge_payload
            )
            relationship_ids = [i for i in (_uuid(r["uuid"]) for r in rows) if i]
        return summary_ids, relationship_ids

    summary_ids, relationship_ids = _commit_once(driver, _save)
    return GraphWriteResult(
        node_ids={MemoryNodeType.MEMORY_SUMMARY.value: summary_ids},
        relationship_count=len(relationship_ids),
    )


__all__ = [
    "GRAPH_WRITE_DEADLOCK_BACKOFF_SECONDS",
    "MAX_GRAPH_WRITE_ATTEMPTS",
    "SPECIAL_ENTITY_NAMES",
    "write_memory_graph",
    "write_memory_summaries",
]
