"""Graph node / edge construction (API parity).

Ported from the API's ``steps/graph_build_step.py`` and the UserSource
subgraph builder in ``WritePipeline``. Field values, names, defaults and
edge shapes match the API so both write paths produce the same graph.
"""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from src.application.write.graph.dialogue import (
    ChunkData,
    DialogData,
    StatementData,
    TripletExtractionInfo,
)
from src.domain.write.graph.models import (
    AssistantConversationEdge,
    AssistantOriginalNode,
    AssistantPrunedEdge,
    AssistantPrunedNode,
    ChunkNode,
    ConversationNode,
    DialogueNode,
    EntityEntityEdge,
    ExtractedEntityNode,
    MemoryGraphWriteCommand,
    PerceptualEdge,
    PerceptualNode,
    StatementChunkEdge,
    StatementEntityEdge,
    StatementNode,
    UserSourceEdge,
    UserSourceNode,
)

logger = logging.getLogger(__name__)

PERCEPTUAL_EDGE_TYPE_MAP: dict[str, int] = {
    "image": 101,
    "video": 102,
    "audio": 103,
    "document": 104,
}
_PERCEPTUAL_ENTITY_SIMILARITY_THRESHOLD = 0.5
_PERCEPTUAL_FALLBACK_MIN_SIM = 0.15

_USER_SOURCE_EXCLUDED_ENTITY_NAMES = frozenset(
    {
        "用户",
        "我",
        "user",
        "i",
        "ai助手",
        "助手",
        "助理",
        "ai",
        "assistant",
        "ai回复",
        "ai assistant",
    }
)
_USER_SOURCE_SIMILARITY_THRESHOLD = 0.5


def _cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(float(a) * float(b) for a, b in zip(left, right, strict=True))
    norm_l = math.sqrt(sum(float(a) * float(a) for a in left))
    norm_r = math.sqrt(sum(float(b) * float(b) for b in right))
    if norm_l == 0.0 or norm_r == 0.0:
        return 0.0
    return dot / (norm_l * norm_r)


def _coalesce_connect_strength(obj: Any, default: str = "Strong") -> str:
    val = getattr(obj, "connect_strength", None)
    return val if val is not None else default


def _resolve_perceptual_type(file_type: str | None) -> tuple[str, int]:
    type_name = (file_type or "document").lower()
    type_id = PERCEPTUAL_EDGE_TYPE_MAP.get(type_name)
    if type_id is not None:
        return type_name, type_id
    return "document", PERCEPTUAL_EDGE_TYPE_MAP["document"]


def _perceptual_match_text(perceptual: PerceptualNode) -> str:
    topic = (perceptual.topic or "").strip()
    if topic:
        return topic
    keywords = perceptual.keywords or []
    if keywords:
        joined = " ".join(k for k in keywords if k and str(k).strip())
        if joined:
            return joined
    summary = (perceptual.summary or "").strip()
    if summary:
        return summary
    return ""


def _build_dialogue_node(dialog: DialogData) -> DialogueNode:
    return DialogueNode(
        name=dialog.id,
        id=dialog.id,
        content=dialog.content,
        dialog_embedding=dialog.dialog_embedding,
        ref_id=dialog.ref_id,
        end_user_id=dialog.end_user_id,
        run_id=dialog.run_id,
        created_at=dialog.created_at,
        config_id=dialog.config_id,
        write_mode="normal",
    )


def _build_chunk_node(
    chunk: ChunkData, chunk_idx: int, dialog: DialogData
) -> ChunkNode:
    return ChunkNode(
        name=f"Chunk_{chunk.id}",
        id=chunk.id,
        content=chunk.content,
        speaker=chunk.speaker,
        chunk_embedding=chunk.chunk_embedding,
        metadata=dict(chunk.metadata or {}),
        dialog_id=dialog.id,
        end_user_id=dialog.end_user_id,
        run_id=dialog.run_id,
        created_at=dialog.created_at,
        sequence_number=chunk_idx,
    )


def _build_perceptual_node(p: Any, file_type: str) -> PerceptualNode:
    meta = getattr(p, "meta_data", None) or {}
    content_meta = meta.get("content", {}) if isinstance(meta, dict) else {}
    return PerceptualNode(
        name=f"Perceptual_{p.id}",
        id=str(p.id),
        end_user_id=str(p.end_user_id),
        created_at=p.created_time,
        perceptual_type=int(p.perceptual_type),
        file_path=p.file_path or "",
        file_name=p.file_name or "",
        file_ext=p.file_ext or "",
        summary=p.summary or "",
        keywords=content_meta.get("keywords", []),
        topic=content_meta.get("topic", ""),
        domain=content_meta.get("domain", ""),
        file_type=file_type,
        summary_embedding=None,
    )


def _build_statement_node(
    statement: StatementData, chunk: ChunkData, dialog: DialogData
) -> StatementNode:
    tv = statement.temporal_validity
    return StatementNode(
        name=f"Statement_{statement.id}",
        id=statement.id,
        end_user_id=dialog.end_user_id,
        statement=statement.statement,
        statement_embedding=statement.statement_embedding,
        speaker=statement.speaker,
        stmt_type=statement.stmt_type,
        temporal_info=statement.temporal_info,
        emotion_type=statement.emotion_type,
        emotion_intensity=statement.emotion_intensity,
        emotion_keywords=list(statement.emotion_keywords or []),
        emotion_subject=statement.emotion_subject,
        emotion_target=statement.emotion_target,
        has_unsolved_reference=statement.has_unsolved_reference,
        is_permanent=statement.is_permanent,
        dialog_at=statement.dialog_at,
        chunk_id=chunk.id,
        connect_strength=_coalesce_connect_strength(statement),
        run_id=dialog.run_id,
        valid_at=tv.valid_at if tv else None,
        invalid_at=tv.invalid_at if tv else None,
        created_at=dialog.created_at,
        config_id=dialog.config_id,
    )


def _build_entity_node(
    entity: Any, statement: StatementData, dialog: DialogData
) -> ExtractedEntityNode:
    return ExtractedEntityNode(
        id=entity.id,
        entity_idx=entity.entity_idx,
        name=entity.name,
        name_embedding=entity.name_embedding,
        entity_type=entity.type,
        type_id=entity.type_id,
        type_description=entity.type_description,
        description=entity.description,
        example=entity.example,
        aliases=list(entity.aliases or []),
        is_explicit_memory=entity.is_explicit_memory,
        connect_strength=_coalesce_connect_strength(entity),
        statement_id=statement.id,
        end_user_id=dialog.end_user_id,
        run_id=dialog.run_id,
        created_at=dialog.created_at,
        config_id=dialog.config_id,
        extraction_count=1,
    )


def _build_stmt_chunk_edge(
    statement: StatementData, chunk: ChunkData, dialog: DialogData
) -> StatementChunkEdge:
    return StatementChunkEdge(
        source=statement.id,
        target=chunk.id,
        end_user_id=dialog.end_user_id,
        run_id=dialog.run_id,
        created_at=dialog.created_at,
    )


def _build_stmt_entity_edge(
    statement: StatementData, entity: Any, dialog: DialogData
) -> StatementEntityEdge:
    return StatementEntityEdge(
        source=statement.id,
        target=entity.id,
        connect_strength=_coalesce_connect_strength(entity),
        end_user_id=dialog.end_user_id,
        run_id=dialog.run_id,
        created_at=dialog.created_at,
    )


def _build_entity_entity_edge(
    triplet: Any,
    subject_entity_id: str,
    object_entity_id: str,
    statement: StatementData,
    dialog: DialogData,
) -> EntityEntityEdge:
    tv = statement.temporal_validity
    return EntityEntityEdge(
        source=subject_entity_id,
        target=object_entity_id,
        relation_type=triplet.predicate,
        relation_type_id=triplet.predicate_id,
        relation_type_surface=triplet.predicate_surface,
        relation_type_description=triplet.predicate_description,
        statement=statement.statement,
        source_statement_id=statement.id,
        end_user_id=dialog.end_user_id,
        run_id=dialog.run_id,
        created_at=dialog.created_at,
        valid_at=tv.valid_at if tv else None,
        invalid_at=tv.invalid_at if tv else None,
    )


def _batch_embed_perceptual_summaries(
    perceptual_nodes: list[PerceptualNode],
    embed_documents: Callable[[list[str]], list[list[float]]] | None,
) -> None:
    if not embed_documents:
        return
    indexed = [
        (i, node.summary) for i, node in enumerate(perceptual_nodes) if node.summary
    ]
    if not indexed:
        return
    try:
        summaries = [s for _, s in indexed]
        embeddings = embed_documents(summaries)
        for (idx, _), emb in zip(indexed, embeddings, strict=False):
            perceptual_nodes[idx].summary_embedding = emb
    except Exception as exc:  # noqa: BLE001
        logger.warning("Perceptual summary embedding failed: %s", exc)


def _batch_embed_perceptual_match_texts(
    perceptual_nodes: list[PerceptualNode],
    embed_documents: Callable[[list[str]], list[list[float]]],
) -> dict[str, list[float]]:
    pairs: list[tuple[str, str]] = []
    for node in perceptual_nodes:
        text = _perceptual_match_text(node)
        if text:
            pairs.append((node.id, text))
    if not pairs:
        return {}
    try:
        texts = [t for _, t in pairs]
        embeddings = embed_documents(texts)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Perceptual match-text embedding failed for %d nodes: %s",
            len(pairs),
            exc,
        )
        return {}
    return {pid: emb for (pid, _), emb in zip(pairs, embeddings, strict=False)}


def _build_perceptual_entity_edges(
    perceptual_nodes: list[PerceptualNode],
    entity_nodes: list[ExtractedEntityNode],
    embed_documents: Callable[[list[str]], list[list[float]]] | None,
) -> list[PerceptualEdge]:
    if not perceptual_nodes or not entity_nodes:
        return []
    if embed_documents is None:
        logger.warning("embedder unavailable, skipping perceptual-entity edges")
        return []
    match_embeddings = _batch_embed_perceptual_match_texts(
        perceptual_nodes, embed_documents
    )
    if not match_embeddings:
        return []
    edges: list[PerceptualEdge] = []
    for perceptual in perceptual_nodes:
        match_embedding = match_embeddings.get(perceptual.id)
        if match_embedding is None:
            continue
        p_type_name, p_type_id = _resolve_perceptual_type(perceptual.file_type)
        matched_count = 0
        best_sim = -1.0
        best_entity: ExtractedEntityNode | None = None
        for entity in entity_nodes:
            if not entity.name_embedding:
                continue
            sim = _cosine_similarity(match_embedding, entity.name_embedding)
            if sim > best_sim:
                best_sim = sim
                best_entity = entity
            if sim < _PERCEPTUAL_ENTITY_SIMILARITY_THRESHOLD:
                continue
            edges.append(
                PerceptualEdge(
                    source=entity.id,
                    target=perceptual.id,
                    end_user_id=perceptual.end_user_id,
                    run_id=perceptual.run_id,
                    created_at=perceptual.created_at,
                    perceptual_type=p_type_name,
                    perceptual_type_id=p_type_id,
                    source_type="entity",
                )
            )
            matched_count += 1
        if (
            matched_count == 0
            and best_entity is not None
            and best_sim >= _PERCEPTUAL_FALLBACK_MIN_SIM
        ):
            edges.append(
                PerceptualEdge(
                    source=best_entity.id,
                    target=perceptual.id,
                    end_user_id=perceptual.end_user_id,
                    run_id=perceptual.run_id,
                    created_at=perceptual.created_at,
                    perceptual_type=p_type_name,
                    perceptual_type_id=p_type_id,
                    source_type="entity",
                )
            )
    return edges


def _populate_assistant_pruning(
    command: MemoryGraphWriteCommand, dialog: DialogData
) -> None:
    records = (dialog.metadata or {}).get("assistant_pruning_records", [])
    if not records:
        return
    conv_id = (dialog.metadata or {}).get("conversation_id", "")
    if conv_id:
        command.conversation_nodes.append(
            ConversationNode(
                id=conv_id,
                name=f"Conversation_{conv_id[:8]}",
                end_user_id=dialog.end_user_id,
                run_id=dialog.run_id,
                created_at=dialog.created_at,
                conversation_id=conv_id,
            )
        )
    for record in records:
        pair_id = record["pair_id"]
        if not record.get("original_text", "").strip():
            continue
        original_id = f"orig_{pair_id}"
        pruned_id = f"pruned_{pair_id}"
        command.assistant_original_nodes.append(
            AssistantOriginalNode(
                id=original_id,
                name=f"AssistantOriginal_{pair_id[:8]}",
                end_user_id=dialog.end_user_id,
                run_id=dialog.run_id,
                created_at=dialog.created_at,
                pair_id=pair_id,
                dialog_id=dialog.id,
                text=record["original_text"],
            )
        )
        if conv_id:
            command.assistant_conversation_edges.append(
                AssistantConversationEdge(
                    source=original_id,
                    target=conv_id,
                    end_user_id=dialog.end_user_id,
                    run_id=dialog.run_id,
                    created_at=dialog.created_at,
                )
            )
        if record["pruned_text"] == "NULL":
            continue
        command.assistant_pruned_nodes.append(
            AssistantPrunedNode(
                id=pruned_id,
                name=f"AssistantPruned_{pair_id[:8]}",
                end_user_id=dialog.end_user_id,
                run_id=dialog.run_id,
                created_at=dialog.created_at,
                pair_id=pair_id,
                dialog_id=dialog.id,
                text=record["pruned_text"],
                memory_type=record["memory_type"],
            )
        )
        command.assistant_pruned_edges.append(
            AssistantPrunedEdge(
                source=original_id,
                target=pruned_id,
                end_user_id=dialog.end_user_id,
                run_id=dialog.run_id,
                created_at=dialog.created_at,
                pair_id=pair_id,
            )
        )


def build_graph_command(
    dialog: DialogData,
    *,
    embed_documents: Callable[[list[str]], list[list[float]]] | None = None,
) -> MemoryGraphWriteCommand:
    """Build the command from one dialog after extraction/embeddings."""

    command = MemoryGraphWriteCommand()
    command.dialogue_nodes.append(_build_dialogue_node(dialog))

    entity_id_set: set[str] = set()
    perceptual_id_set: set[str] = set()
    chunk_perceptual_records: list[tuple[str, str, str, DialogData]] = []

    for chunk_idx, chunk in enumerate(dialog.chunks):
        command.chunk_nodes.append(_build_chunk_node(chunk, chunk_idx, dialog))
        for file_object, file_type in chunk.files:
            perceptual_key = str(file_object.id)
            if perceptual_key not in perceptual_id_set:
                perceptual_id_set.add(perceptual_key)
                command.perceptual_nodes.append(
                    _build_perceptual_node(file_object, file_type)
                )
            chunk_perceptual_records.append(
                (chunk.id, perceptual_key, file_type, dialog)
            )

        for statement in chunk.statements:
            command.statement_nodes.append(
                _build_statement_node(statement, chunk, dialog)
            )
            command.statement_chunk_edges.append(
                _build_stmt_chunk_edge(statement, chunk, dialog)
            )
            if not statement.triplet_extraction_info:
                continue
            info: TripletExtractionInfo = statement.triplet_extraction_info
            entity_idx_to_id: dict[int, str] = {}
            for index, entity in enumerate(info.entities):
                entity_idx_to_id[entity.entity_idx] = entity.id
                entity_idx_to_id[index] = entity.id
                if entity.id not in entity_id_set:
                    command.entity_nodes.append(
                        _build_entity_node(entity, statement, dialog)
                    )
                    entity_id_set.add(entity.id)
                command.statement_entity_edges.append(
                    _build_stmt_entity_edge(statement, entity, dialog)
                )
            for triplet in info.triplets:
                subject_id = entity_idx_to_id.get(triplet.subject_id)
                object_id = entity_idx_to_id.get(triplet.object_id)
                if subject_id and object_id:
                    command.entity_edges.append(
                        _build_entity_entity_edge(
                            triplet, subject_id, object_id, statement, dialog
                        )
                    )

    seen_chunk_perceptual: set[tuple[str, str]] = set()
    for chunk_id, perceptual_id, file_type, dd in chunk_perceptual_records:
        pair = (chunk_id, perceptual_id)
        if pair in seen_chunk_perceptual:
            continue
        seen_chunk_perceptual.add(pair)
        p_type_name, p_type_id = _resolve_perceptual_type(file_type)
        command.perceptual_edges.append(
            PerceptualEdge(
                source=chunk_id,
                target=perceptual_id,
                end_user_id=dd.end_user_id,
                run_id=dd.run_id,
                created_at=dd.created_at,
                perceptual_type=p_type_name,
                perceptual_type_id=p_type_id,
                source_type="chunk",
            )
        )
    _batch_embed_perceptual_summaries(command.perceptual_nodes, embed_documents)
    command.perceptual_edges.extend(
        _build_perceptual_entity_edges(
            command.perceptual_nodes, command.entity_nodes, embed_documents
        )
    )
    _populate_assistant_pruning(command, dialog)
    return command


def select_entities_for_user_source(
    hint_name: str,
    entities: Sequence[ExtractedEntityNode],
    *,
    embed_query: Callable[[str], list[float]] | None,
) -> list[ExtractedEntityNode]:
    hint_emb: list[float] | None = None
    if embed_query is not None and hint_name:
        try:
            hint_emb = embed_query(hint_name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("UserSource hint embedding failed, connecting all: %s", exc)
    matched: list[ExtractedEntityNode] = []
    for entity in entities:
        if (
            entity.name
            and entity.name.lower().strip() in _USER_SOURCE_EXCLUDED_ENTITY_NAMES
        ):
            continue
        if hint_emb and entity.name_embedding:
            if (
                _cosine_similarity(hint_emb, entity.name_embedding)
                < _USER_SOURCE_SIMILARITY_THRESHOLD
            ):
                continue
        matched.append(entity)
    return matched


def attach_user_source_subgraph(
    command: MemoryGraphWriteCommand,
    *,
    user_pruning_info: dict[str, Any],
    embed_query: Callable[[str], list[float]] | None,
    embed_documents: Callable[[list[str]], list[list[float]]] | None,
    clock: Callable[[], datetime],
) -> None:
    """API ``_build_user_source_subgraph`` (Step 3.5)."""

    from src.domain.shared.clock import to_iso_z

    node_id = uuid.uuid4().hex
    now_iso = to_iso_z(clock())
    run_id = (
        command.dialogue_nodes[0].run_id
        if command.dialogue_nodes
        else uuid.uuid4().hex
    )
    text_embedding = None
    original_text = user_pruning_info.get("original_text") or ""
    if embed_query is not None and original_text:
        try:
            from src.infrastructure.llm.embedding_text_limits import truncate_for_embedding

            text_embedding = embed_query(truncate_for_embedding(original_text))
        except Exception as exc:  # noqa: BLE001
            logger.warning("UserSource text_embedding failed (write continues): %s", exc)
    node_name = (
        user_pruning_info.get("topic_entity_hint") or f"UserSource_{node_id[:8]}"
    )
    user_source = UserSourceNode(
        id=node_id,
        name=node_name,
        end_user_id=command.dialogue_nodes[0].end_user_id,
        run_id=run_id,
        created_at=now_iso,
        message_seq=int(user_pruning_info.get("message_seq") or 0),
        original_text=original_text,
        pruned_text=user_pruning_info.get("pruned_text") or "",
        text_embedding=text_embedding,
    )
    matched = select_entities_for_user_source(
        node_name, command.entity_nodes, embed_query=embed_query
    )
    command.user_source_nodes = [user_source]
    command.user_source_edges = [
        UserSourceEdge(
            id=uuid.uuid4().hex,
            source=node_id,
            target=entity.id,
            end_user_id=user_source.end_user_id,
            run_id=run_id,
            created_at=now_iso,
        )
        for entity in matched
    ]
    logger.info(
        "[UserSource] node=%s name=%s total_entities=%d matched=%d original_len=%d",
        node_id[:8],
        node_name,
        len(command.entity_nodes),
        len(matched),
        len(original_text),
    )


__all__ = [
    "PERCEPTUAL_EDGE_TYPE_MAP",
    "attach_user_source_subgraph",
    "build_graph_command",
    "select_entities_for_user_source",
]