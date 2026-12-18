"""Write-pipeline debug snapshots (API ``WriteSnapshotRecorder`` parity).

Ported from ``api/app/core/memory/utils/debug/pipeline_snapshot.py`` and
``write_snapshot_recorder.py`` to the blocking worker. The API uploads each
stage as JSON to shared storage under ``extract_snapshot/...``; this module
keeps the same keys, payload shapes and no-op/silent-failure semantics, and
delegates the actual object upload to a ``SnapshotUploader`` port.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from src.application.ports.write.snapshot import SnapshotUploader
from src.application.write.graph.dialogue import DialogData, StatementData
from src.domain.shared.clock import to_iso_z, utc_now_naive

logger = logging.getLogger(__name__)

_SNAPSHOT_PREFIX = "extract_snapshot"
_SNAPSHOT_CONTENT_TYPE = "application/json"


def _safe_serialize(obj: Any) -> Any:
    """Convert objects to JSON-serializable form (API parity)."""
    if obj is None:
        return None
    if isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, (list, tuple)):
        return [_safe_serialize(item) for item in obj]
    if isinstance(obj, dict):
        return {str(key): _safe_serialize(value) for key, value in obj.items()}
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if hasattr(obj, "__dataclass_fields__"):
        from dataclasses import asdict

        return asdict(obj)
    if hasattr(obj, "__dict__"):
        return {
            key: _safe_serialize(value)
            for key, value in obj.__dict__.items()
            if not key.startswith("_")
        }
    return str(obj)


def upload_stage_snapshot(
    uploader: SnapshotUploader,
    snapshot_dir: str,
    stage_name: str,
    data: Any,
) -> bool:
    """Serialize one stage and upload it; failures only log a warning."""
    file_key = f"{snapshot_dir}/{stage_name}.json"
    try:
        serialized = _safe_serialize(data)
        json_bytes = json.dumps(
            serialized, ensure_ascii=False, indent=2, default=str
        ).encode("utf-8")
        uploader.upload(
            object_key=file_key,
            content=json_bytes,
            content_type=_SNAPSHOT_CONTENT_TYPE,
        )
        logger.debug("[Snapshot] %s → %s", stage_name, file_key)
        return True
    except Exception as exc:  # noqa: BLE001 - snapshots are diagnostic only
        logger.warning("[Snapshot] 保存 %s 失败: %s", stage_name, exc)
        return False


class PipelineSnapshot:
    """Dump each pipeline stage's output to shared storage."""

    def __init__(
        self,
        *,
        end_user_id: str,
        uploader: SnapshotUploader,
        enabled: bool = True,
        conversation_id: str | None = None,
        message_seq: int | None = None,
        source: str | None = None,
        extra_metadata: Mapping[str, Any] | None = None,
        now: Callable[[], datetime] = utc_now_naive,
    ) -> None:
        self.enabled = enabled
        self.end_user_id = end_user_id
        self.conversation_id = conversation_id
        self.message_seq = message_seq
        self.source = source
        self.extra_metadata: dict[str, Any] = dict(extra_metadata or {})
        self._uploader = uploader
        self._now = now
        self._prefix: str | None = None

        if self.enabled:
            ts = now().strftime("%Y%m%d_%H%M%S")
            seq_part = (
                f"seq_{int(message_seq):06d}_{ts}"
                if message_seq is not None
                else f"seq_unknown_{ts}"
            )
            if conversation_id:
                self._prefix = (
                    f"{_SNAPSHOT_PREFIX}/{end_user_id}/"
                    f"{conversation_id}/{seq_part}"
                )
            elif source:
                self._prefix = (
                    f"{_SNAPSHOT_PREFIX}/{end_user_id}/"
                    f"{source}/{seq_part}"
                )
            else:
                self._prefix = f"{_SNAPSHOT_PREFIX}/{end_user_id}_{ts}"
            logger.debug("[Snapshot] 已启用，前缀: %s", self._prefix)

    @property
    def directory(self) -> str | None:
        return self._prefix

    def save_stage(self, stage_name: str, data: Any) -> None:
        if not self.enabled or self._prefix is None:
            return
        upload_stage_snapshot(self._uploader, self._prefix, stage_name, data)

    def save_summary(self, stats: dict[str, Any]) -> None:
        if not self.enabled or self._prefix is None:
            return
        summary: dict[str, Any] = {
            "end_user_id": self.end_user_id,
            "conversation_id": self.conversation_id,
            "message_seq": self.message_seq,
            "timestamp": to_iso_z(self._now()),
            "stats": stats,
        }
        if self.extra_metadata:
            summary.update(_safe_serialize(self.extra_metadata) or {})
        self.save_stage("0_summary", summary)


class WriteSnapshotRecorder:
    """Semantic recorder for each graph-write stage (API parity)."""

    def __init__(
        self,
        *,
        end_user_id: str,
        uploader: SnapshotUploader,
        enabled: bool = True,
        conversation_id: str | None = None,
        message_seq: int | None = None,
        source: str | None = None,
        extra_metadata: Mapping[str, Any] | None = None,
        now: Callable[[], datetime] = utc_now_naive,
    ) -> None:
        self._snapshot = PipelineSnapshot(
            end_user_id=end_user_id,
            uploader=uploader,
            enabled=enabled,
            conversation_id=conversation_id,
            message_seq=message_seq,
            source=source,
            extra_metadata=extra_metadata,
            now=now,
        )

    @property
    def enabled(self) -> bool:
        return self._snapshot.enabled

    @property
    def snapshot_dir(self) -> str | None:
        return self._snapshot.directory

    @property
    def snapshot(self) -> PipelineSnapshot:
        return self._snapshot

    def record_pruning_results(self, pruning_records: list[Any]) -> None:
        all_records = list(pruning_records) if pruning_records else []
        all_records.sort(key=lambda item: item.get("message_seq", 0))
        self._snapshot.save_stage("1_user_assistant_pruning", all_records)

    def record_stage_outputs(self, stage_outputs: Mapping[str, Any] | None) -> None:
        if not stage_outputs:
            return
        self._record_statements(
            stage_outputs.get("statement_results", {}),
            stage_outputs.get("statement_inputs", {}),
        )
        self._record_triplets(stage_outputs.get("triplet_results", {}))
        self._record_emotions(stage_outputs.get("emotion_results", {}))
        self._record_embeddings(stage_outputs.get("embedding_output"))

    def record_graph_before_dedup(self, graph: Any) -> None:
        entity_edges = getattr(graph, "entity_entity_edges", None)
        if entity_edges is None:
            entity_edges = getattr(graph, "entity_edges", []) or []
        stmt_entity_edges = getattr(graph, "stmt_entity_edges", None)
        if stmt_entity_edges is None:
            stmt_entity_edges = getattr(graph, "statement_entity_edges", []) or []
        self._snapshot.save_stage(
            "6_nodes_edges_before_dedup",
            {
                "dialogue_nodes_count": len(graph.dialogue_nodes),
                "chunk_nodes_count": len(graph.chunk_nodes),
                "statement_nodes_count": len(graph.statement_nodes),
                "entity_nodes": [
                    {
                        "id": entity.id,
                        "name": entity.name,
                        "entity_type": entity.entity_type,
                        "type_id": entity.type_id,
                        "description": entity.description,
                    }
                    for entity in graph.entity_nodes
                ],
                "entity_entity_edges": [
                    {
                        "source": edge.source,
                        "target": edge.target,
                        "relation_type": edge.relation_type,
                        "relation_type_id": edge.relation_type_id,
                        "relation_type_surface": edge.relation_type_surface,
                        "statement": edge.statement,
                    }
                    for edge in entity_edges
                ],
                "stmt_entity_edges_count": len(stmt_entity_edges),
            },
        )

    def record_dedup_result(self, dedup_result: Any) -> None:
        entity_edges = getattr(dedup_result, "entity_entity_edges", None)
        if entity_edges is None:
            entity_edges = getattr(dedup_result, "entity_edges", []) or []
        self._snapshot.save_stage(
            "7_after_dedup",
            {
                "entity_nodes": [
                    {
                        "id": entity.id,
                        "name": entity.name,
                        "entity_type": entity.entity_type,
                        "description": entity.description,
                    }
                    for entity in dedup_result.entity_nodes
                ],
                "entity_entity_edges": [
                    {
                        "source": edge.source,
                        "target": edge.target,
                        "relation_type": edge.relation_type,
                        "statement": edge.statement,
                    }
                    for edge in entity_edges
                ],
            },
        )

    def record_summary(self, stats: dict[str, int]) -> None:
        self._snapshot.save_summary(stats)

    # ── stage serializers ───────────────────────────────────────────────

    @staticmethod
    def _as_dict(value: Any) -> dict[str, Any] | None:
        if isinstance(value, Mapping):
            return dict(value)
        if hasattr(value, "model_dump"):
            return dict(value.model_dump())
        return None

    def _record_statements(
        self,
        stmt_results: Mapping[str, Any],
        stmt_inputs: Mapping[str, Any] | None = None,
    ) -> None:
        inputs = stmt_inputs or {}
        snapshot_data: list[dict[str, Any]] = []
        for dialog_id, chunk_stmts in stmt_results.items():
            chunk_inputs = inputs.get(dialog_id, {})
            for chunk_id, stmts in chunk_stmts.items():
                step_input = chunk_inputs.get(chunk_id)
                full = self._as_dict(step_input) if step_input is not None else None
                input_dump: dict[str, Any] | None = None
                if full is not None:
                    ctx = full.get("supporting_context") or {}
                    before_msgs = ctx.get("before_msgs") or []
                    after_msgs = ctx.get("after_msgs") or []
                    input_dump = {
                        "chunk_id": full.get("chunk_id"),
                        "end_user_id": full.get("end_user_id"),
                        "dialog_at": full.get("dialog_at") or "",
                        "target_content": full.get("target_content"),
                        "supporting_context": {
                            "before_msgs": [
                                {"role": m.get("role", ""), "msg": m.get("msg", "")}
                                for m in before_msgs
                            ],
                            "after_msgs": [
                                {"role": m.get("role", ""), "msg": m.get("msg", "")}
                                for m in after_msgs
                            ],
                        },
                    }
                snapshot_data.append(
                    {
                        "dialog_id": dialog_id,
                        "chunk_id": chunk_id,
                        "input": input_dump,
                        "outputs": [
                            self._as_dict(stmt) or {} for stmt in stmts
                        ],
                    }
                )
        self._snapshot.save_stage("2_statement_outputs", snapshot_data)

    def _record_triplets(self, triplet_results: Mapping[str, Any]) -> None:
        snapshot_data: dict[str, Any] = {}
        for _dialog_id, stmt_triplets in triplet_results.items():
            for stmt_id, triplet_out in stmt_triplets.items():
                snapshot_data[stmt_id] = self._as_dict(triplet_out) or {}
        self._snapshot.save_stage("3_triplet_outputs", snapshot_data)

    def _record_emotions(self, emotion_results: Mapping[str, Any]) -> None:
        snapshot_data: dict[str, Any] = {}
        for stmt_id, emotion in emotion_results.items():
            value = self._as_dict(emotion)
            if value is not None:
                snapshot_data[stmt_id] = value
        self._snapshot.save_stage("4_emotion_outputs", snapshot_data)

    def _record_embeddings(self, emb_output: Any) -> None:
        emb_data = self._as_dict(emb_output)
        if not emb_data:
            return
        for key in ("statement_embeddings", "chunk_embeddings", "entity_embeddings"):
            if key in emb_data and isinstance(emb_data[key], dict):
                emb_data[key] = {
                    item_key: value[:5] if isinstance(value, list) else value
                    for item_key, value in emb_data[key].items()
                }
        if "dialog_embeddings" in emb_data and isinstance(
            emb_data["dialog_embeddings"], list
        ):
            emb_data["dialog_embeddings"] = [
                value[:5] if isinstance(value, list) else value
                for value in emb_data["dialog_embeddings"]
            ]
        self._snapshot.save_stage("5_embedding_outputs", emb_data)


# ── pipeline-state adapters ─────────────────────────────────────────────


def _supporting_context(dialog: DialogData) -> dict[str, list[dict[str, str]]]:
    payload = (dialog.metadata or {}).get("supporting_context")
    if payload is not None:
        return {
            "before_msgs": [
                {"role": item["role"], "msg": item["msg"]}
                for item in payload.get("before_msgs", [])
            ],
            "after_msgs": [
                {"role": item["role"], "msg": item["msg"]}
                for item in payload.get("after_msgs", [])
            ],
        }
    before: list[dict[str, str]] = []
    if dialog.content:
        before.append({"role": "context", "msg": dialog.content})
    return {"before_msgs": before, "after_msgs": []}


def _statement_output(statement: StatementData) -> dict[str, Any]:
    validity = statement.temporal_validity
    valid_at = validity.valid_at if validity and validity.valid_at is not None else "NULL"
    invalid_at = (
        validity.invalid_at if validity and validity.invalid_at is not None else "NULL"
    )
    return {
        "statement_id": statement.id,
        "statement_text": statement.statement,
        "statement_type": statement.stmt_type,
        "temporal_type": statement.temporal_info,
        "speaker": statement.speaker or "user",
        "has_emotional_state": statement.has_emotional_state,
        "is_permanent": statement.is_permanent,
        "valid_at": valid_at,
        "invalid_at": invalid_at,
        "has_unsolved_reference": statement.has_unsolved_reference,
        "dialog_at": statement.dialog_at or "",
    }


def _triplet_output(statement: StatementData) -> dict[str, Any]:
    info = statement.triplet_extraction_info
    if not info:
        return {"entities": [], "triplets": []}
    return {
        "entities": [
            {
                "entity_idx": entity.entity_idx,
                "name": entity.name,
                "type": entity.type,
                "type_id": entity.type_id,
                "type_description": entity.type_description,
                "description": entity.description,
                "is_explicit_memory": entity.is_explicit_memory,
            }
            for entity in info.entities
        ],
        "triplets": [
            {
                "subject_name": triplet.subject_name,
                "subject_id": triplet.subject_id,
                "predicate": triplet.predicate,
                "predicate_id": triplet.predicate_id,
                "predicate_surface": triplet.predicate_surface,
                "predicate_description": triplet.predicate_description,
                "object_name": triplet.object_name,
                "object_id": triplet.object_id,
            }
            for triplet in info.triplets
        ],
    }


def _embedding_output(dialogs: Sequence[DialogData]) -> dict[str, Any]:
    statement_embeddings: dict[str, list[float]] = {}
    chunk_embeddings: dict[str, list[float]] = {}
    dialog_embeddings: list[list[float]] = []
    entity_embeddings: dict[str, list[float]] = {}
    seen_entity_keys: set[str] = set()
    for dialog in dialogs:
        if dialog.dialog_embedding is not None:
            dialog_embeddings.append(dialog.dialog_embedding)
        for chunk in dialog.chunks:
            if chunk.chunk_embedding is not None:
                chunk_embeddings[chunk.id] = chunk.chunk_embedding
            for statement in chunk.statements:
                if statement.statement_embedding is not None:
                    statement_embeddings[statement.id] = statement.statement_embedding
                info = statement.triplet_extraction_info
                if not info:
                    continue
                for entity in info.entities:
                    key = f"{entity.entity_idx}_{entity.name}"
                    if key in seen_entity_keys:
                        continue
                    seen_entity_keys.add(key)
                    if entity.name_embedding is not None:
                        entity_embeddings[key] = entity.name_embedding
    return {
        "statement_embeddings": statement_embeddings,
        "chunk_embeddings": chunk_embeddings,
        "dialog_embeddings": dialog_embeddings,
        "entity_embeddings": entity_embeddings,
    }


def build_stage_outputs(dialogs: Sequence[DialogData]) -> dict[str, Any]:
    """Project extracted dialogs into the API stage-output snapshot shape."""
    statement_results: dict[str, dict[str, list[dict[str, Any]]]] = {}
    statement_inputs: dict[str, dict[str, dict[str, Any]]] = {}
    triplet_results: dict[str, dict[str, dict[str, Any]]] = {}
    for dialog in dialogs:
        supporting_context = _supporting_context(dialog)
        dialog_statements: dict[str, list[dict[str, Any]]] = {}
        dialog_inputs: dict[str, dict[str, Any]] = {}
        dialog_triplets: dict[str, dict[str, Any]] = {}
        for chunk in dialog.chunks:
            if chunk.speaker == "assistant":
                continue
            dialog_inputs[chunk.id] = {
                "chunk_id": chunk.id,
                "end_user_id": dialog.end_user_id,
                "dialog_at": chunk.dialog_at or "",
                "target_content": chunk.content,
                "supporting_context": supporting_context,
            }
            dialog_statements[chunk.id] = [
                _statement_output(statement) for statement in chunk.statements
            ]
            for statement in chunk.statements:
                dialog_triplets[statement.id] = _triplet_output(statement)
        if dialog_statements:
            statement_results[dialog.id] = dialog_statements
            statement_inputs[dialog.id] = dialog_inputs
        if dialog_triplets:
            triplet_results[dialog.id] = dialog_triplets
    return {
        "statement_results": statement_results,
        "statement_inputs": statement_inputs,
        "triplet_results": triplet_results,
        "emotion_results": {},
        "embedding_output": _embedding_output(dialogs),
    }


def build_snapshot_stats(command: Any) -> dict[str, int]:
    """The API ``ExtractionResult.stats`` counters for one graph command."""
    return {
        "dialogue_count": len(command.dialogue_nodes),
        "chunk_count": len(command.chunk_nodes),
        "statement_count": len(command.statement_nodes),
        "entity_count": len(command.entity_nodes),
        "perceptual_count": len(command.perceptual_nodes),
        "relation_count": len(command.entity_edges),
    }


__all__ = [
    "PipelineSnapshot",
    "WriteSnapshotRecorder",
    "build_snapshot_stats",
    "build_stage_outputs",
    "upload_stage_snapshot",
]
