"""Orchestration of one graph-write unit.

Ported from the API's ``WritePipeline.run`` shape: the steps run in a fixed order
and the failure boundary is explicit —

1. build the Dialogue node for the target message;
2. extract statements, entities and relations from the pruned content;
3. commit the graph in one Neo4j transaction;
4. queue one projection event per node that transaction actually changed;
5. dispatch incremental clustering without blocking the result.

Summaries, emotion backfill and reflection hooks live in their own modules and
are wired by the composition root; this class only sequences what it is given, so
each of those can be tested on its own.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from memory_storage_schema.labels import MemoryNodeType

from src.application.ports.write.graph import (
    BackfillStatementEmotions,
    DispatchIncrementalClustering,
    ExtractGraph,
    FetchDialogueEmotions,
    GenerateGraphEmbeddings,
    GenerateSummary,
    GraphStore,
    PublishNodeEvent,
    WriteGraphPayload,
    WriteGraphResult,
)
from src.application.write.dialogue_ids import build_dialogue_id
from src.domain.write.graph.models import (
    ChunkNode,
    DialogueNode,
    EntityEntityEdge,
    ExtractedEntityNode,
    MemoryGraphWriteCommand,
    StatementChunkEdge,
    StatementEntityEdge,
    StatementNode,
)
from src.domain.write_alerts import ExtractionAlert
from src.domain.write_emotion import (
    apply_inherited_emotions,
    select_normal_side_backfills,
)

logger = logging.getLogger(__name__)

#: Namespace for content-addressed node ids. Re-running an extraction over the
#: same message must MERGE the same Statement/Entity node, not append a second.
_NODE_NAMESPACE = uuid.UUID("6f9619ff-8b86-d011-b42d-00c04fc964ff")

#: Result key -> node label, for turning a commit result into projection events.
_LABEL_FOR_KEY: dict[str, str] = {
    MemoryNodeType.DIALOGUE.value: MemoryNodeType.DIALOGUE.value,
    MemoryNodeType.CHUNK.value: MemoryNodeType.CHUNK.value,
    MemoryNodeType.STATEMENT.value: MemoryNodeType.STATEMENT.value,
    MemoryNodeType.EXTRACTED_ENTITY.value: MemoryNodeType.EXTRACTED_ENTITY.value,
    MemoryNodeType.MEMORY_SUMMARY.value: MemoryNodeType.MEMORY_SUMMARY.value,
}


def stable_id(*parts: object) -> str:
    """A content-addressed node id, stable across replays of the same message."""

    return str(uuid.uuid5(_NODE_NAMESPACE, "|".join(str(part) for part in parts)))


def resolve_created_at(payload: WriteGraphPayload, now: Callable[[], datetime]) -> datetime:
    """Pick the timestamp for the Dialogue node.

    API parity, in order: the message's own ``dialog_at``, then the task's
    ``dispatch_at`` (the moment it was queued), then the worker's clock. The
    fallback chain matters because a slow queue must not rewrite history.
    """

    raw = payload.target_message.get("dialog_at") or payload.target_message.get(
        "created_at"
    )
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=UTC)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)

    if payload.dispatch_at:
        try:
            return datetime.fromisoformat(payload.dispatch_at.replace("Z", "+00:00"))
        except ValueError:
            pass
    return now()


def _speaker_for(role: str) -> str:
    """Map a message role onto the graph's speaker vocabulary."""

    return "assistant" if str(role).strip().lower() in {"assistant", "ai"} else "user"


@dataclass(frozen=True, slots=True)
class GraphWritePipeline:
    """Run one validated unit: build -> extract -> commit -> project -> cluster."""

    extractor: ExtractGraph
    store: GraphStore
    publish: PublishNodeEvent
    dispatch_cluster: DispatchIncrementalClustering
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    #: Optional post-commit hook, used by the emotion handshake and the counters.
    on_committed: Callable[[WriteGraphPayload, str], None] | None = None
    #: Optional chunk summariser; ``None`` writes the graph without summaries.
    summaries: GenerateSummary | None = None
    #: Optional vector step; a failure degrades the write, never fails it.
    embeddings: GenerateGraphEmbeddings | None = None
    #: Optional fast-write emotion source (Step 3.4) and its backfill (Step 4.1).
    emotions: FetchDialogueEmotions | None = None
    emotion_backfill: BackfillStatementEmotions | None = None
    #: API parity: ``memory_config.emotion_enabled`` gates both hand-shake steps.
    emotion_enabled: bool = False

    def execute(
        self, payload: WriteGraphPayload, *, attempt_token: str = ""
    ) -> WriteGraphResult:
        del attempt_token  # the unit is not replayable; nothing depends on it
        run_id = uuid.uuid4().hex
        created_at = resolve_created_at(payload, self.clock)
        speaker = _speaker_for(str(payload.target_message.get("role", "user")))
        content = str(payload.target_message.get("content") or "").strip()

        dialogue_id = build_dialogue_id(
            payload.conversation_id,
            payload.message_seq,
            payload.source or "service_api",
            payload.end_user_id,
        )

        extracted = self.extractor.extract(
            dialogue_id=dialogue_id,
            content=content,
            speaker=speaker,
            language=payload.language,
            config_id=payload.config_id,
            end_user_id=payload.end_user_id,
            run_id=run_id,
            context_before=payload.context_before,
            context_after=payload.context_after,
            dialog_at=created_at,
        )

        command = self._build_command(
            payload=payload,
            dialogue_id=dialogue_id,
            content=content,
            speaker=speaker,
            created_at=created_at,
            run_id=run_id,
            extracted=extracted,
        )

        # Vectors first: the commit must carry them, and a provider failure
        # degrades the unit instead of failing it.
        embedding_error: str | None = None
        degraded_alert: ExtractionAlert | None = None
        if self.embeddings is not None:
            embedding_error = self.embeddings.apply(command)
            if embedding_error is not None:
                degraded_alert = ExtractionAlert.embedding_generation_failed(
                    detail=embedding_error.partition(": ")[2] or embedding_error
                )

        self._inherit_fast_write_emotion(payload, command)

        result = self.store.write_graph(command)
        for key, ids in (getattr(result, "node_ids", {}) or {}).items():
            label = _LABEL_FOR_KEY.get(key, key)
            # API parity: one event per distinct node, never two for one identity.
            for node_id in dict.fromkeys(ids):
                self.publish(label, node_id, "upsert")

        self._backfill_after_store(payload, command, result)
        self._write_summary(
            payload=payload,
            dialogue_id=dialogue_id,
            content=content,
            created_at=created_at,
            run_id=run_id,
        )

        if self.on_committed is not None:
            self.on_committed(payload, dialogue_id)

        # Clustering is best effort: a failed dispatch must not fail a committed
        # write, or the producer would retry and duplicate the graph.
        try:
            self.dispatch_cluster(payload.end_user_id, payload.config_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "incremental clustering dispatch failed: end_user=%s error=%s",
                payload.end_user_id,
                exc,
            )

        return WriteGraphResult(
            status="success",
            dialogue_id=dialogue_id,
            statement_count=len(command.statement_nodes),
            entity_count=len(command.entity_nodes),
            relationship_count=getattr(result, "relationship_count", 0),
            degraded_error=extracted.degraded_error or embedding_error,
            degraded_alert=degraded_alert,
        )

    def _inherit_fast_write_emotion(
        self, payload: WriteGraphPayload, command: MemoryGraphWriteCommand
    ) -> None:
        """Step 3.4: take the emotion the fast write already classified.

        The fast path runs a BERT classifier on the user turn and stores the
        result on the Dialogue; re-classifying here would both cost a call and
        risk disagreeing with it. Only user statements inherit, and only from a
        Dialogue still marked fast.

        Never fatal: a failed read leaves the emotion empty, which the
        post-commit hand-shake still covers.
        """

        if self.emotions is None or not self.emotion_enabled:
            return
        if not command.statement_nodes:
            return
        chunk_to_dialog = {chunk.id: chunk.dialog_id for chunk in command.chunk_nodes}
        dialogue_ids = sorted(
            {
                chunk_to_dialog[node.chunk_id]
                for node in command.statement_nodes
                if node.speaker == "user" and node.chunk_id in chunk_to_dialog
            }
        )
        if not dialogue_ids:
            return

        try:
            fetched = self.emotions.fetch(
                end_user_id=payload.end_user_id, dialogue_ids=dialogue_ids
            )
        except Exception as exc:  # noqa: BLE001 - inheritance is best effort
            logger.warning(
                "fast-write emotion read failed: end_user=%s error=%s",
                payload.end_user_id,
                exc,
            )
            return

        inherited = apply_inherited_emotions(
            command.statement_nodes, command.chunk_nodes, fetched.rows
        )
        if inherited:
            logger.info(
                "inherited fast-write emotion: end_user=%s statements=%s dialogues=%s",
                payload.end_user_id,
                inherited,
                len(fetched.rows),
            )
        elif fetched.reason is not None:
            # Most often ``not_found``: the fast write has not landed yet, and
            # the hand-shake after this commit will pick it up.
            logger.debug(
                "no fast-write emotion to inherit: end_user=%s reason=%s",
                payload.end_user_id,
                fetched.reason,
            )

    def _backfill_after_store(
        self,
        payload: WriteGraphPayload,
        command: MemoryGraphWriteCommand,
        result: Any,
    ) -> None:
        """Step 4.1: fill statements a fast write could not reach.

        Covers the race the Step 3.4 read cannot see: the fast write committed
        between that read and this commit. The pre-write state recorded by the
        commit says the Dialogue was fast and had an emotion, so the statements
        that are still empty are exactly the ones to fill.
        """

        if self.emotion_backfill is None or not self.emotion_enabled:
            return
        states = getattr(result, "dialogue_states", {}) or {}
        if not states:
            return

        try:
            selected = select_normal_side_backfills(
                states, command.statement_nodes, command.chunk_nodes
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("emotion hand-shake selection failed: error=%s", exc)
            return

        for dialogue_id, emotion, emotion_score in selected:
            try:
                updated = self.emotion_backfill.backfill(
                    end_user_id=payload.end_user_id,
                    dialogue_id=dialogue_id,
                    emotion=emotion,
                    emotion_score=emotion_score,
                )
            except Exception as exc:  # noqa: BLE001 - the graph is already committed
                logger.warning(
                    "emotion hand-shake backfill failed: dialogue=%s error=%s",
                    dialogue_id,
                    exc,
                )
                continue
            if updated:
                logger.info(
                    "backfilled statement emotions after a late fast write: "
                    "dialogue=%s statements=%s",
                    dialogue_id,
                    updated,
                )

    def _write_summary(
        self,
        *,
        payload: WriteGraphPayload,
        dialogue_id: str,
        content: str,
        created_at: datetime,
        run_id: str,
    ) -> None:
        """Summarise the chunk and commit the node, after the graph is durable.

        A summary is derived data: the extraction may yield nothing to summarise,
        and the model may fail. Both are a skipped node, so the committed graph
        still stands and the unit is not retried into a duplicate.
        """

        if self.summaries is None:
            return
        chunk_id = stable_id("chunk", dialogue_id)
        try:
            summary = self.summaries.summarize(
                dialogue_id=dialogue_id,
                chunk_id=chunk_id,
                content=content,
                end_user_id=payload.end_user_id,
                run_id=run_id,
                created_at=created_at,
                config_id=payload.config_id,
                language=payload.language,
            )
        except Exception as exc:  # noqa: BLE001 - derived data must not fail the write
            logger.warning(
                "chunk summary failed: dialogue=%s error=%s", dialogue_id, exc
            )
            return
        if summary is None:
            return

        try:
            result = self.store.write_summaries([summary])
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "chunk summary commit failed: dialogue=%s error=%s", dialogue_id, exc
            )
            return

        label = _LABEL_FOR_KEY[MemoryNodeType.MEMORY_SUMMARY.value]
        for node_id in (getattr(result, "node_ids", {}) or {}).get(
            MemoryNodeType.MEMORY_SUMMARY.value, []
        ):
            self.publish(label, node_id, "upsert")

    def _build_command(
        self,
        *,
        payload: WriteGraphPayload,
        dialogue_id: str,
        content: str,
        speaker: str,
        created_at: datetime,
        run_id: str,
        extracted: Any,
    ) -> MemoryGraphWriteCommand:
        chunk_id = stable_id("chunk", dialogue_id)
        chunk = ChunkNode(
            id=chunk_id,
            name=f"chunk-{payload.message_seq}",
            end_user_id=payload.end_user_id,
            run_id=run_id,
            created_at=created_at,
            dialog_id=dialogue_id,
            content=content,
            speaker=speaker,
            sequence_number=0,
            start_index=0,
            end_index=len(content),
        )

        statement_nodes: list[StatementNode] = []
        statement_chunk_edges: list[StatementChunkEdge] = []
        statement_entity_edges: list[StatementEntityEdge] = []

        entity_nodes: dict[str, ExtractedEntityNode] = {}
        entity_edges: list[EntityEntityEdge] = []

        for index, raw in enumerate(extracted.statements):
            text = str(raw.get("statement") or "").strip()
            if not text:
                continue
            statement_id = stable_id("statement", dialogue_id, index, text)
            statement_nodes.append(
                StatementNode(
                    id=statement_id,
                    name=f"statement-{index}",
                    end_user_id=payload.end_user_id,
                    run_id=run_id,
                    created_at=created_at,
                    chunk_id=chunk_id,
                    stmt_type=str(raw.get("stmt_type") or "fact"),
                    statement=text,
                    speaker=str(raw.get("speaker") or speaker),
                    emotion_type=raw.get("emotion_type"),
                    emotion_intensity=raw.get("emotion_intensity"),
                    temporal_info=raw.get("temporal_info"),
                    valid_at=raw.get("valid_at"),
                    invalid_at=raw.get("invalid_at"),
                    dialog_at=created_at,
                    has_unsolved_reference=bool(raw.get("has_unsolved_reference")),
                    is_permanent=bool(raw.get("is_permanent")),
                    config_id=payload.config_id or None,
                    importance_score=float(raw.get("importance_score") or 0.5),
                )
            )
            statement_chunk_edges.append(
                StatementChunkEdge(
                    id=stable_id("contains", statement_id),
                    source=statement_id,
                    target=chunk_id,
                    end_user_id=payload.end_user_id,
                    run_id=run_id,
                    created_at=created_at,
                )
            )
            for name in raw.get("entities") or ():
                entity = self._entity(
                    name=str(name),
                    payload=payload,
                    run_id=run_id,
                    created_at=created_at,
                    statement_id=statement_id,
                    entity_nodes=entity_nodes,
                )
                statement_entity_edges.append(
                    StatementEntityEdge(
                        source=statement_id,
                        target=entity.id,
                        end_user_id=payload.end_user_id,
                        run_id=run_id,
                        created_at=created_at,
                        connect_strength=str(raw.get("connect_strength") or "strong"),
                    )
                )

        for raw in extracted.entities:
            name = str(raw.get("name") or "").strip()
            if not name:
                continue
            entity = self._entity(
                name=name,
                payload=payload,
                run_id=run_id,
                created_at=created_at,
                statement_id=str(raw.get("statement_id") or ""),
                entity_nodes=entity_nodes,
            )
            # First description wins within one unit; the Cypher merges the rest.
            if raw.get("description"):
                entity.description = str(raw["description"])
            if raw.get("entity_type"):
                entity.entity_type = str(raw["entity_type"])
            if raw.get("type_id") is not None:
                entity.type_id = int(raw["type_id"])
            if raw.get("type_description"):
                entity.type_description = str(raw["type_description"])
            if raw.get("is_explicit_memory") is not None:
                entity.is_explicit_memory = bool(raw["is_explicit_memory"])

        for raw in extracted.relations:
            # Entities are keyed by their normalised name, so a relation must be
            # looked up the same way or every case- or space-sensitive name would
            # silently drop its edge.
            source = entity_nodes.get(str(raw.get("source") or "").strip().lower())
            target = entity_nodes.get(str(raw.get("target") or "").strip().lower())
            if source is None or target is None:
                # A relation to an entity this unit did not write would dangle.
                continue
            entity_edges.append(
                EntityEntityEdge(
                    source=source.id,
                    target=target.id,
                    end_user_id=payload.end_user_id,
                    run_id=run_id,
                    created_at=created_at,
                    relation_type=str(raw.get("relation_type") or "related_to"),
                    relation_type_id=raw.get("relation_type_id"),
                    relation_type_surface=str(raw.get("relation_type_surface") or ""),
                    relation_type_description=str(
                        raw.get("relation_type_description") or ""
                    ),
                    relation_value=raw.get("relation_value"),
                    statement=str(raw.get("statement") or ""),
                    source_statement_id=str(raw.get("source_statement_id") or ""),
                    valid_at=raw.get("valid_at"),
                    invalid_at=raw.get("invalid_at"),
                )
            )

        return MemoryGraphWriteCommand(
            dialogue_nodes=[
                DialogueNode(
                    id=dialogue_id,
                    name=f"dialogue-{payload.message_seq}",
                    end_user_id=payload.end_user_id,
                    run_id=run_id,
                    created_at=created_at,
                    ref_id="",
                    content=content,
                    config_id=payload.config_id or None,
                    write_mode="normal",
                )
            ],
            chunk_nodes=[chunk],
            statement_nodes=statement_nodes,
            entity_nodes=list(entity_nodes.values()),
            entity_edges=entity_edges,
            statement_chunk_edges=statement_chunk_edges,
            statement_entity_edges=statement_entity_edges,
        )

    @staticmethod
    def _entity(
        *,
        name: str,
        payload: WriteGraphPayload,
        run_id: str,
        created_at: datetime,
        statement_id: str,
        entity_nodes: dict[str, ExtractedEntityNode],
    ) -> ExtractedEntityNode:
        key = name.strip().lower()
        existing = entity_nodes.get(key)
        if existing is not None:
            return existing
        node = ExtractedEntityNode(
            id=stable_id("entity", payload.end_user_id, key),
            name=name.strip(),
            end_user_id=payload.end_user_id,
            run_id=run_id,
            created_at=created_at,
            statement_id=statement_id,
        )
        entity_nodes[key] = node
        return node


__all__ = ["GraphWritePipeline", "resolve_created_at", "stable_id"]
