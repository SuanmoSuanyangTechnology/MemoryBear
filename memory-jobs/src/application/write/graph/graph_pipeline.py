"""Orchestration of one graph-write unit (API WritePipeline parity).

Steps mirror the API's ``WritePipeline.run``:

1. language detection over the window; dialog_at normalisation; file
   preprocessing; semantic pruning (with DB refresh/persist);
2. chunking (role-prefixed chunks, long-message sub-chunks);
3. statement extraction + classification, triplet extraction;
4. three embedding phases;
5. graph build + first-layer entity dedup + assistant-pruning nodes;
6. fast-write emotion inheritance; UserSource subgraph;
7. cross-role alias cleanup + permanent-memory slot allocation;
8. one Neo4j commit + one projection event per changed node;
9. post-commit emotion backfill; per-chunk summaries; commit hooks.

Clustering is deliberately not dispatched from this job.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from src.application.write.graph.permanent_memory import match_statement_permanent
from memory_storage_schema.labels import MemoryNodeType

from src.application.ports.outbox.outbox_write import OutboxEnqueueError
from src.application.ports.write.graph import (
    BackfillStatementEmotions,
    FetchDialogueEmotions,
    GenerateSummary,
    GraphStore,
    PublishNodeEvent,
    PublishNodeEvents,
    WriteGraphPayload,
    WriteGraphResult,
)
from src.application.write.graph.dedup import (
    clean_cross_role_aliases,
    deduplicate_entities_and_edges,
)
from src.application.write.graph.dialogue import (
    DialogData,
    TripletExtractionInfo,
    get_chunked_dialogs,
)
from src.application.write.graph.embedding import (
    apply_embedding_results,
    embed_dialog_chunks,
    embed_entities,
    embed_statements,
    run_embedding_phases,
)
from src.application.write.graph.engine_display import (
    build_write_engine_display_events,
)
from src.application.write.graph.graph_builder import (
    attach_user_source_subgraph,
    build_graph_command,
)
from src.application.write.graph.preference.engine import build_preference_snapshot
from src.application.write.graph.pruning import (
    convert_pruning_records,
    prune_messages,
)
from src.application.write.graph.snapshot import (
    build_snapshot_stats,
    build_stage_outputs,
)
from src.common.dialogue_time import ensure_dialog_at
from src.domain.shared.clock import utc_now_naive
from src.domain.shared.language import detect_memory_language
from src.domain.write.graph.models import (
    MemoryGraphWriteCommand,
    StatementNode,
)
from src.domain.write_alerts import ExtractionAlert
from src.domain.write_emotion import (
    apply_inherited_emotions,
    is_inheritable_dialogue_id,
    select_normal_side_backfills,
)

logger = logging.getLogger(__name__)

_LABEL_FOR_KEY: dict[str, str] = {
    MemoryNodeType.DIALOGUE.value: MemoryNodeType.DIALOGUE.value,
    MemoryNodeType.CHUNK.value: MemoryNodeType.CHUNK.value,
    MemoryNodeType.STATEMENT.value: MemoryNodeType.STATEMENT.value,
    MemoryNodeType.EXTRACTED_ENTITY.value: MemoryNodeType.EXTRACTED_ENTITY.value,
    MemoryNodeType.MEMORY_SUMMARY.value: MemoryNodeType.MEMORY_SUMMARY.value,
}

_FILE_SUMMARY_RE = re.compile(r"<input-file-summary>.*?</input-file-summary>", re.DOTALL)


@dataclass(slots=True)
class _PreferenceRun:
    """One in-flight preference side branch and its wall-clock deadline."""

    engine: Any
    future: Future
    executor: ThreadPoolExecutor
    deadline: float
    memory_message_id: str = ""


@dataclass(slots=True)
class _SummaryRun:
    """In-flight per-chunk summary generation started before extraction."""

    futures: list[tuple[DialogData, Any, Future]]
    executor: ThreadPoolExecutor


@dataclass(frozen=True, slots=True)
class GraphWritePipeline:
    """Run one validated unit with the API's normal-write semantics."""

    extractor: Any
    store: GraphStore
    publish: PublishNodeEvent
    #: API parity: one outbox batch for all changed nodes of a commit. When
    #: omitted, falls back to per-event ``publish`` for older callers/tests.
    publish_batch: PublishNodeEvents | None = None
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    on_committed: Callable[[WriteGraphPayload, str], None] | None = None
    summaries: GenerateSummary | None = None
    embedder: Any | None = None
    #: Deprecated compatibility alias: a ``GraphEmbeddingStep`` (with ``.embed``).
    embeddings: Any | None = None
    emotions: FetchDialogueEmotions | None = None
    emotion_backfill: BackfillStatementEmotions | None = None
    emotion_enabled: bool = False
    # ── extraction-input collaborators (API WritePipeline steps) ────────
    chunker_strategy: str = "RecursiveChunker"
    pruning_enabled: bool = False
    pruning_threshold: float = 0.5
    pruning_store: Any | None = None
    extract_pruning_client: Any | None = None
    file_preprocessor: Any | None = None
    memory_config: Any | None = None
    llm_client: Any | None = None
    assistant_alias_fetcher: Callable[[str], set[str]] | None = None
    permanent_memory: Any | None = None
    #: API WritePipeline preference side branch (``PreferenceEngine``); optional.
    preference: Any | None = None
    # ── API WritePipeline side-effect collaborators ─────────────────────
    stats_cache: Any | None = None
    engine_display: Any | None = None
    display_records: Any | None = None
    #: Optional per-unit ``WriteSnapshotRecorder`` factory (API debug parity).
    snapshot_recorder_factory: Callable[..., Any] | None = None

    def execute(
        self, payload: WriteGraphPayload, *, attempt_token: str = ""
    ) -> WriteGraphResult:
        del attempt_token
        target_message: dict[str, Any] = dict(payload.target_message)
        context_before: list[dict[str, Any]] = [dict(m) for m in payload.context_before]
        context_after: list[dict[str, Any]] = [dict(m) for m in payload.context_after]
        source = payload.source
        ref_id = uuid.uuid4().hex

        # ── language detection (API WritePipeline.run) ──────────────────
        language = payload.language
        all_messages = context_before + [target_message] + context_after
        user_content = " ".join(
            _FILE_SUMMARY_RE.sub("", str(msg.get("content", ""))).strip()
            for msg in all_messages
            if isinstance(msg, dict)
            and msg.get("role") == "user"
            and msg.get("content")
        )
        if user_content:
            language = detect_memory_language(user_content)

        # ── dialog_at normalisation ─────────────────────────────────────
        dialog_at = ensure_dialog_at(
            target_message.get("dialog_at")
            or payload.dispatch_at
            or target_message.get("created_at")
        )
        target_message = {**target_message, "dialog_at": dialog_at}

        # API WritePipeline starts the preference branch here, using the
        # pre-pruning/pre-file-summary message snapshot.
        preference_run = self._start_preference_branch(
            payload=payload,
            source=source,
            target_message=target_message,
            context_before=context_before,
        )
        recorder = self._start_snapshot_recorder(
            payload=payload,
            source=source,
            language=language,
            dialog_at=dialog_at,
            ref_id=ref_id,
            target_message=target_message,
            context_before=context_before,
            context_after=context_after,
        )
        try:
            return self._execute_with_preference(
                payload=payload,
                source=source,
                target_message=target_message,
                context_before=context_before,
                context_after=context_after,
                language=language,
                preference_run=preference_run,
                recorder=recorder,
                ref_id=ref_id,
            )
        finally:
            self._cancel_preference_branch(preference_run)

    def _start_snapshot_recorder(
        self,
        *,
        payload: WriteGraphPayload,
        source: str,
        language: str,
        dialog_at: str,
        ref_id: str,
        target_message: dict[str, Any],
        context_before: list[dict[str, Any]],
        context_after: list[dict[str, Any]],
    ) -> Any | None:
        """Create the per-unit snapshot recorder before file preprocessing."""
        if self.snapshot_recorder_factory is None:
            return None
        content = str(target_message.get("content", "") or "")
        extra_metadata = {
            "mode": "sliding_window",
            "ref_id": ref_id,
            "source": source,
            "dispatch_at": payload.dispatch_at,
            "dialog_at": dialog_at,
            "language": language,
            "target_content_preview": content[:200],
            "target_content_length": len(content),
            "context_before_count": len(context_before),
            "context_after_count": len(context_after),
        }
        try:
            return self.snapshot_recorder_factory(
                end_user_id=payload.end_user_id,
                conversation_id=payload.conversation_id,
                message_seq=payload.message_seq,
                source=source or None,
                extra_metadata=extra_metadata,
            )
        except Exception as exc:  # noqa: BLE001 - debug only
            logger.warning("snapshot recorder creation failed: %s", exc)
            return None

    def _execute_with_preference(
        self,
        *,
        payload: WriteGraphPayload,
        source: str,
        target_message: dict[str, Any],
        context_before: list[dict[str, Any]],
        context_after: list[dict[str, Any]],
        language: str,
        preference_run: _PreferenceRun | None,
        recorder: Any | None = None,
        ref_id: str = "",
    ) -> WriteGraphResult:
        if not ref_id:
            ref_id = uuid.uuid4().hex
        # ── file preprocessing ──────────────────────────────────────────
        if self.file_preprocessor is not None:
            batches = [
                batch
                for batch in ([target_message], context_before, context_after)
                if batch
            ]

            def _preprocess(batch: list[dict[str, Any]]) -> None:
                try:
                    self.file_preprocessor.preprocess_files(
                        messages=batch,
                        end_user_id=payload.end_user_id,
                        memory_config=self.memory_config,
                    )
                except Exception as exc:  # noqa: BLE001 - API logs per file
                    logger.warning(
                        "file preprocessing failed: end_user=%s error=%s",
                        payload.end_user_id,
                        exc,
                    )

            # API parity: target, before and after batches preprocess concurrently.
            if len(batches) > 1:
                with ThreadPoolExecutor(
                    max_workers=len(batches), thread_name_prefix="graph-files"
                ) as executor:
                    list(executor.map(_preprocess, batches))
            elif batches:
                _preprocess(batches[0])

        # ── Step 1: pruning ─────────────────────────────────────────────
        window = context_before + [target_message] + context_after
        pruning_client = self.llm_client or getattr(self.extractor, "model", None)
        all_pruned, pruning_records = prune_messages(
            messages=window,
            pruning_enabled=self.pruning_enabled,
            llm_client=pruning_client,
            end_user_id=payload.end_user_id,
            conversation_id=payload.conversation_id,
            source=source,
            language=language,
            persist=True,
            store=self.pruning_store,
            extract_pruning_client=self.extract_pruning_client,
        )
        target_idx = len(context_before)
        context_before_pruned = all_pruned[:target_idx]
        messages = [all_pruned[target_idx]]
        context_after_pruned = all_pruned[target_idx + 1 :]

        if recorder is not None and self.pruning_enabled:
            recorder.record_pruning_results(pruning_records)

        user_pruning_info: dict[str, Any] | None = None
        if pruning_records:
            target_pruning = next(
                (
                    r
                    for r in pruning_records
                    if r.get("message_seq") == payload.message_seq
                    and r.get("type") == "user_pruning"
                    and r.get("source") in ("llm", "model")
                    and (r.get("output") or {}).get("should_process_user_msg")
                ),
                None,
            )
            if target_pruning:
                original_text = target_pruning["input"]["msgs"][0]["msg"]
                output = target_pruning["output"]
                user_pruning_info = {
                    "original_text": original_text,
                    "pruned_text": output.get("processed_user_msg", ""),
                    "message_seq": payload.message_seq,
                    "conversation_id": payload.conversation_id
                    or f"{payload.end_user_id}_{source}",
                    "topic_entity_hint": output.get(
                        "processed_user_topic_entity_hint", ""
                    ),
                }
            else:
                target_pruning_db = next(
                    (
                        r
                        for r in pruning_records
                        if r.get("message_seq") == payload.message_seq
                        and r.get("type") == "user_pruning"
                        and r.get("source") == "db"
                        and (r.get("output") or {}).get("topic_entity_hint")
                    ),
                    None,
                )
                if target_pruning_db:
                    original_text = target_pruning_db["input"]["msgs"][0]["msg"]
                    output = target_pruning_db["output"]
                    user_pruning_info = {
                        "original_text": original_text,
                        "pruned_text": output.get("pruned_content", ""),
                        "message_seq": payload.message_seq,
                        "conversation_id": payload.conversation_id
                        or f"{payload.end_user_id}_{source}",
                        "topic_entity_hint": output.get("topic_entity_hint", ""),
                    }

        # ── Step 2: chunking ────────────────────────────────────────────
        dialogue_suffix = str(target_message.get("_dialogue_suffix") or "")
        chunked_dialogs = get_chunked_dialogs(
            chunker_strategy=self.chunker_strategy,
            end_user_id=payload.end_user_id,
            messages=messages,
            ref_id=ref_id,
            config_id=str(payload.config_id),
            workspace_id=payload.workspace_id,
            context_before=context_before_pruned,
            context_after=context_after_pruned,
            conversation_id=payload.conversation_id,
            message_seq=payload.message_seq,
            source=source,
            dialogue_id_suffix=dialogue_suffix,
            now=utc_now_naive,
        )
        if pruning_records:
            converted = convert_pruning_records(
                pruning_records, payload.end_user_id, source
            )
            for dd in chunked_dialogs:
                existing = dd.metadata.get("assistant_pruning_records", [])
                dd.metadata["assistant_pruning_records"] = existing + converted
        if payload.conversation_id:
            conv_id = payload.conversation_id
        elif source:
            conv_id = f"{payload.end_user_id}_{source}"
        else:
            conv_id = f"batch_{payload.end_user_id}_{ref_id}"
        for dd in chunked_dialogs:
            dd.metadata["conversation_id"] = conv_id

        # API parity: summary generation starts concurrently with extraction
        # and is awaited (and written) after the graph commit.
        summary_run = self._start_summary_branch(chunked_dialogs, language)
        try:
            embedding_error, degraded_alert = (
                self._run_extraction_and_embeddings(
                    payload=payload,
                    chunked_dialogs=chunked_dialogs,
                    language=language,
                )
            )
            if recorder is not None:
                recorder.record_stage_outputs(build_stage_outputs(chunked_dialogs))
            result = self._execute_after_extraction(
                payload=payload,
                chunked_dialogs=chunked_dialogs,
                preference_run=preference_run,
                user_pruning_info=user_pruning_info,
                embedding_error=embedding_error,
                degraded_alert=degraded_alert,
                summary_run=summary_run,
                recorder=recorder,
            )
            summary_run = None
            return result
        finally:
            self._cancel_summary_branch(summary_run)

    def _run_extraction_and_embeddings(
        self,
        *,
        payload: WriteGraphPayload,
        chunked_dialogs: list[DialogData],
        language: str,
    ) -> tuple[str | None, ExtractionAlert | None]:
        """Run extraction and the three embedding phases with API concurrency.

        Phase 1 (statement extraction) overlaps chunk/dialog embedding; phase 2
        (triplet extraction) overlaps statement embedding; phase 3 (entity
        embedding) runs after triplets. Statement extraction is a critical
        step: every chunk task completes, then the first error is raised —
        matching the API orchestrator instead of short-circuiting.
        """

        if not hasattr(self.extractor, "extract_statements"):
            legacy_error = self._extract_legacy(chunked_dialogs, language, payload)
            embedding_error = legacy_error
            for dialog in chunked_dialogs:
                error = run_embedding_phases(
                    dialog=dialog,
                    embed_documents=self._embed_documents(),
                )
                if error is not None and embedding_error is None:
                    embedding_error = error
            alert = None
            if embedding_error is not None:
                detail = embedding_error.partition(": ")[2] or embedding_error
                alert = ExtractionAlert.embedding_generation_failed(detail=detail)
            return embedding_error, alert

        embed_documents = self._embed_documents()
        phase1_by_dialog: list[tuple[dict[str, list[float]], list[list[float]], str | None]] = []
        statement_tasks = [
            (dialog, chunk)
            for dialog in chunked_dialogs
            for chunk in dialog.chunks
            if chunk.speaker != "assistant"
        ]
        first_statement_error: BaseException | None = None

        # ── Phase 1: statements + chunk/dialog embeddings ───────────────
        executor = ThreadPoolExecutor(
            max_workers=max(1, len(statement_tasks) + len(chunked_dialogs)),
            thread_name_prefix="graph-extract",
        )
        phase1_futures: list[Future] = []
        statement_futures: list[Future] = []
        try:
            if embed_documents is not None:
                phase1_futures = [
                    executor.submit(
                        embed_dialog_chunks,
                        dialog=dialog,
                        embed_documents=embed_documents,
                    )
                    for dialog in chunked_dialogs
                ]
            statement_futures = [
                executor.submit(
                    self.extractor.extract_statements,
                    dialog=dialog,
                    chunk=chunk,
                    language=language,
                )
                for dialog, chunk in statement_tasks
            ]
            future_tasks = {
                future: task
                for future, task in zip(
                    statement_futures, statement_tasks, strict=True
                )
            }
            for future in as_completed(statement_futures):
                dialog, chunk = future_tasks[future]
                try:
                    statements = future.result()
                except BaseException as exc:  # noqa: BLE001 - wait all, raise first
                    logger.error(
                        "Statement extraction failed for chunk %s: %s",
                        chunk.id,
                        exc,
                    )
                    chunk.statements = []
                    if first_statement_error is None:
                        first_statement_error = exc
                    continue
                for stmt in statements:
                    stmt.end_user_id = dialog.end_user_id
                    stmt.speaker = chunk.speaker
                chunk.statements = statements
            for future in phase1_futures:
                try:
                    phase1_by_dialog.append(future.result())
                except BaseException as exc:  # noqa: BLE001 - mirror gather
                    logger.warning("Chunk/dialog embedding failed: %s", exc)
                    phase1_by_dialog.append(({}, [], None))
        finally:
            executor.shutdown(wait=True)
        if first_statement_error is not None:
            raise first_statement_error

        # ── Phase 2: triplets + statement embeddings ────────────────────
        statement_list = [
            (dialog, statement)
            for dialog in chunked_dialogs
            for chunk in dialog.chunks
            for statement in chunk.statements
            if statement.speaker != "assistant"
        ]
        phase2_by_dialog: list[tuple[dict[str, list[float]], str | None]] = [
            ({}, None) for _ in chunked_dialogs
        ]
        if statement_list or embed_documents is not None:
            executor = ThreadPoolExecutor(
                max_workers=max(1, len(statement_list) + len(chunked_dialogs)),
                thread_name_prefix="graph-extract",
            )
            phase2_futures: list[Future] = []
            triplet_futures: list[Future] = []
            try:
                if embed_documents is not None:
                    phase2_futures = [
                        executor.submit(
                            embed_statements,
                            dialog=dialog,
                            embed_documents=embed_documents,
                        )
                        for dialog in chunked_dialogs
                    ]
                triplet_futures = [
                    executor.submit(
                        self._extract_triplets_safe,
                        dialog=dialog,
                        statement=statement,
                        language=language,
                    )
                    for dialog, statement in statement_list
                ]
                for (_dialog, statement), future in zip(
                    statement_list, triplet_futures, strict=True
                ):
                    statement.triplet_extraction_info = future.result()
                if phase2_futures:
                    phase2_by_dialog = []
                    for future in phase2_futures:
                        try:
                            phase2_by_dialog.append(future.result())
                        except BaseException as exc:  # noqa: BLE001 - mirror gather
                            logger.warning("Statement embedding failed: %s", exc)
                            phase2_by_dialog.append(({}, None))
            finally:
                executor.shutdown(wait=True)

        # ── Phase 3: entity name embeddings ─────────────────────────────
        phase3_by_dialog: list[tuple[dict[str, list[float]], str | None]] = []
        for dialog in chunked_dialogs:
            if embed_documents is None:
                phase3_by_dialog.append(({}, None))
                continue
            try:
                phase3_by_dialog.append(
                    embed_entities(
                        dialog=dialog, embed_documents=embed_documents
                    )
                )
            except BaseException as exc:  # noqa: BLE001 - mirror gather
                logger.warning("Entity embedding failed: %s", exc)
                phase3_by_dialog.append(({}, None))

        # ── Assign (API _assign_results) + first degradation ────────────
        embedding_error: str | None = None
        for dialog, phase1, phase2, phase3 in zip(
            chunked_dialogs,
            phase1_by_dialog or [({}, [], None) for _ in chunked_dialogs],
            phase2_by_dialog,
            phase3_by_dialog,
            strict=True,
        ):
            chunk_emb, dialog_emb, error1 = phase1
            stmt_emb, error2 = phase2
            entity_emb, error3 = phase3
            apply_embedding_results(
                dialog,
                chunk_embeddings=chunk_emb,
                dialog_embeddings=dialog_emb,
                statement_embeddings=stmt_emb,
                entity_embeddings=entity_emb,
            )
            for error in (error1, error2, error3):
                if error is not None and embedding_error is None:
                    embedding_error = error

        degraded_alert: ExtractionAlert | None = None
        if embedding_error is not None:
            detail = embedding_error.partition(": ")[2] or embedding_error
            degraded_alert = ExtractionAlert.embedding_generation_failed(
                detail=detail
            )
        return embedding_error, degraded_alert

    def _extract_triplets_safe(
        self,
        *,
        dialog: DialogData,
        statement: Any,
        language: str,
    ) -> TripletExtractionInfo:
        try:
            return self.extractor.extract_triplets(
                dialog=dialog, statement=statement, language=language
            )
        except BaseException as exc:  # noqa: BLE001 - API degrades this statement
            logger.error(
                "Triplet extraction failed for statement %s: %s",
                getattr(statement, "id", "?"),
                exc,
            )
            return TripletExtractionInfo()

    def _execute_after_extraction(
        self,
        *,
        payload: WriteGraphPayload,
        chunked_dialogs: list[DialogData],
        preference_run: _PreferenceRun | None,
        user_pruning_info: dict[str, Any] | None,
        embedding_error: str | None,
        degraded_alert: ExtractionAlert | None,
        summary_run: _SummaryRun | None,
        recorder: Any | None = None,
    ) -> WriteGraphResult:
        # ── Steps 4-7: graph build, dedup, inheritance, UserSource ──────
        dialog = chunked_dialogs[0]
        command = build_graph_command(
            dialog,
            embed_documents=self._embed_documents(),
        )
        if recorder is not None:
            recorder.record_graph_before_dedup(command)
        deduped_entities, stmt_edges, ent_edges = deduplicate_entities_and_edges(
            command.entity_nodes,
            command.statement_entity_edges,
            command.entity_edges,
        )
        command.entity_nodes = deduped_entities
        command.statement_entity_edges = stmt_edges
        command.entity_edges = ent_edges
        if recorder is not None:
            recorder.record_dedup_result(
                SimpleNamespace(
                    entity_nodes=deduped_entities,
                    entity_entity_edges=ent_edges,
                )
            )
            recorder.record_summary(build_snapshot_stats(command))

        self._inherit_fast_write_emotion(payload, command)

        if user_pruning_info is not None:
            attach_user_source_subgraph(
                command,
                user_pruning_info=user_pruning_info,
                embed_query=self._embed_query(),
                embed_documents=self._embed_documents(),
                clock=self.clock,
            )

        self._clean_cross_role_aliases(payload, command)
        self._assign_permanent_slots(payload, command.statement_nodes)

        # ── Step 4: activity stats + store + projection events ──────────
        workspace_id = str(
            getattr(self.memory_config, "workspace_id", "") or payload.workspace_id or ""
        )
        self._update_activity_stats(command, workspace_id)
        try:
            result = self.store.write_graph(command)
            # API parity: the outbox enqueue belongs to the store step; a
            # failed enqueue must roll the stats cache back just like a failed
            # Neo4j commit, because the stats task swallowed its own errors.
            self._publish_events(self._graph_projection_events(result))
        except BaseException:
            self._rollback_activity_stats(workspace_id)
            raise

        self._backfill_after_store(payload, command, result)
        self._write_engine_display_events(payload, command)

        # ── Step 5: per-chunk summaries ─────────────────────────────────
        self._write_summaries(
            payload=payload,
            dialog=dialog,
            summary_run=summary_run,
        )

        # API WritePipeline awaits the preference task after the main write,
        # then emits its display event before returning to the task wrapper.
        self._finish_preference_branch(payload, preference_run)

        if self.on_committed is not None:
            self.on_committed(payload, dialog.id)

        return WriteGraphResult(
            status="success",
            dialogue_id=dialog.id,
            statement_count=len(command.statement_nodes),
            entity_count=len(command.entity_nodes),
            relationship_count=getattr(result, "relationship_count", 0),
            degraded_error=embedding_error,
            degraded_alert=degraded_alert,
        )

    # ── preference side branch (API WritePipeline.run preference_task) ──

    def _resolve_preference_domain(
        self, engine: Any, payload: WriteGraphPayload, source: str
    ) -> str | None:
        timeout = float(getattr(engine, "gate_timeout_seconds", 3.0))
        executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="preference-gate"
        )
        future = executor.submit(
            engine.resolve_domain,
            conversation_id=payload.conversation_id,
            source=source,
        )
        try:
            return future.result(timeout=timeout)
        except FutureTimeoutError:
            logger.warning(
                "[PreferenceGate] resolve domain timeout end_user_id=%s "
                "reason=gate_timeout timeout=%ss",
                payload.end_user_id,
                timeout,
            )
            future.cancel()
            return None
        except Exception as gate_error:  # noqa: BLE001 - gate failure skips only the branch
            logger.error(
                "[PreferenceGate] resolve domain failed end_user_id=%s "
                "reason=gate_error error=%s",
                payload.end_user_id,
                gate_error,
                exc_info=True,
            )
            return None
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    def _start_preference_branch(
        self,
        *,
        payload: WriteGraphPayload,
        source: str,
        target_message: dict[str, Any],
        context_before: list[dict[str, Any]],
    ) -> _PreferenceRun | None:
        engine = self.preference
        if engine is None or not getattr(engine, "enabled", False):
            return None
        if target_message.get("role") != "user":
            return None
        memory_message_id = str(target_message.get("memory_message_id") or "")
        if not memory_message_id:
            return None
        domain = self._resolve_preference_domain(engine, payload, source)
        if not domain:
            return None
        target, history = build_preference_snapshot(
            target_message=target_message,
            context_before=context_before,
            message_seq=payload.message_seq,
        )
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="preference")
        future = executor.submit(
            engine.execute,
            target_message=target,
            history_messages=history,
            domain=domain,
        )
        timeout = float(getattr(engine, "write_timeout_seconds", 300.0))
        return _PreferenceRun(
            engine=engine,
            future=future,
            executor=executor,
            deadline=time.monotonic() + timeout,
            memory_message_id=memory_message_id,
        )

    def _finish_preference_branch(
        self,
        payload: WriteGraphPayload,
        run: _PreferenceRun | None,
    ) -> None:
        if run is None:
            return
        remaining = max(run.deadline - time.monotonic(), 0.0)
        try:
            outcome = run.future.result(timeout=remaining)
        except FutureTimeoutError:
            logger.warning(
                "[Preference] degraded end_user_id=%s reason=timeout",
                payload.end_user_id,
            )
            run.future.cancel()
            return
        except Exception as exc:  # noqa: BLE001 - preference never fails the write
            logger.warning(
                "[Preference] degraded end_user_id=%s reason=%s error=%s",
                payload.end_user_id,
                type(exc).__name__,
                exc,
                exc_info=True,
            )
            return

        logger.info(
            "[Preference] status=%s identified=%s created=%s updated=%s "
            "noop_items=%s reason=%s",
            getattr(outcome, "status", "degraded"),
            getattr(outcome, "identified_count", 0),
            getattr(outcome, "created_count", 0),
            getattr(outcome, "updated_count", 0),
            getattr(outcome, "noop_item_count", 0),
            getattr(outcome, "reason", "invalid_result"),
        )
        if outcome is not None and getattr(outcome, "status", None) == "success":
            try:
                run.engine.publish_display(
                    memory_message_id=run.memory_message_id,
                    result=outcome,
                )
            except Exception:  # noqa: BLE001 - display is best effort
                logger.exception("[EngineDisplay] Preference event write failed")

    def _cancel_preference_branch(
        self, run: _PreferenceRun | None
    ) -> None:
        if run is None:
            return
        # A sync worker cannot interrupt an in-flight blocking call the way the
        # API's coroutine cancellation does; cancelling a queued future and not
        # waiting keeps the main write's timeout/failure budget intact.
        if not run.future.done():
            run.future.cancel()
        run.executor.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def _graph_projection_events(result: Any) -> list[tuple[str, str, str]]:
        events: list[tuple[str, str, str]] = []
        for key, ids in (getattr(result, "node_ids", {}) or {}).items():
            label = _LABEL_FOR_KEY.get(key, key)
            for node_id in dict.fromkeys(ids):
                events.append((label, node_id, "upsert"))
        return events

    def _publish_events(self, events: Sequence[tuple[str, str, str]]) -> None:
        if not events:
            return
        if self.publish_batch is not None:
            self.publish_batch(events)
            return
        for label, node_id, operation in events:
            self.publish(label, node_id, operation)

    def _embed_documents(self) -> Any:
        if self.embedder is not None:
            return getattr(self.embedder, "embed_documents", None)
        if self.embeddings is not None:
            return getattr(self.embeddings, "embed", None)
        return None

    def _embed_query(self) -> Any:
        if self.embedder is not None:
            return getattr(self.embedder, "embed_query", None)
        return None

    def _extract_legacy(
        self,
        chunked_dialogs: list[DialogData],
        language: str,
        payload: WriteGraphPayload,
    ) -> str | None:
        """Compatibility adapter for the pre-parity ``ExtractedUnit`` extractor."""

        from src.application.write.graph.dialogue import (
            EntityData,
            StatementData,
            TemporalValidityRange,
            TripletData,
            TripletExtractionInfo,
        )

        for dialog in chunked_dialogs:
            if not dialog.chunks:
                continue
            chunk = dialog.chunks[0]
            if chunk.speaker == "assistant":
                continue
            unit = self.extractor.extract(
                dialogue_id=dialog.id,
                content=chunk.content,
                speaker=chunk.speaker or "user",
                language=language,
                config_id=dialog.config_id or "",
                end_user_id=dialog.end_user_id,
                run_id=dialog.run_id,
                context_before=(),
                context_after=(),
                dialog_at=chunk.dialog_at,
            )
            entities_by_name: dict[str, EntityData] = {}
            for raw_entity in getattr(unit, "entities", ()) or ():
                name = str(raw_entity.get("name") or "").strip()
                if not name:
                    continue
                key = name.lower()
                known = entities_by_name.get(key)
                if known is None:
                    known = EntityData(
                        entity_idx=int(raw_entity.get("entity_idx") or len(entities_by_name)),
                        name=name,
                        type=str(raw_entity.get("entity_type") or raw_entity.get("type") or ""),
                        type_id=raw_entity.get("type_id"),
                        type_description=str(raw_entity.get("type_description") or ""),
                        description=str(raw_entity.get("description") or ""),
                        is_explicit_memory=bool(raw_entity.get("is_explicit_memory")),
                    )
                    entities_by_name[key] = known
                elif raw_entity.get("description") and not known.description:
                    known.description = str(raw_entity["description"])
            statements = []
            for raw in getattr(unit, "statements", ()) or ():
                text = str(raw.get("statement") or "").strip()
                if not text:
                    continue
                temporal_info = raw.get("temporal_info")
                if isinstance(temporal_info, dict):
                    temporal = str(temporal_info.get("temporal_type") or "ATEMPORAL")
                    valid_at = raw.get("valid_at", temporal_info.get("valid_at"))
                    invalid_at = raw.get("invalid_at", temporal_info.get("invalid_at"))
                else:
                    temporal = str(temporal_info or "ATEMPORAL")
                    valid_at = raw.get("valid_at")
                    invalid_at = raw.get("invalid_at")
                stmt_entities: list[EntityData] = []
                for name in raw.get("entities") or ():
                    clean = str(name).strip()
                    if not clean:
                        continue
                    entity = entities_by_name.get(clean.lower())
                    if entity is None:
                        entity = EntityData(
                            entity_idx=len(entities_by_name),
                            name=clean,
                            type="",
                            description="",
                        )
                        entities_by_name[clean.lower()] = entity
                    stmt_entities.append(entity)
                triplets: list[TripletData] = []
                for raw_rel in getattr(unit, "relations", ()) or ():
                    if str(raw_rel.get("source_statement_id") or "") != str(
                        raw.get("statement_id") or ""
                    ) and raw.get("statement_id"):
                        continue
                    source_name = str(raw_rel.get("source") or "").strip().lower()
                    target_name = str(raw_rel.get("target") or "").strip().lower()
                    if source_name not in {e.name.lower() for e in stmt_entities}:
                        continue
                    if target_name not in {e.name.lower() for e in stmt_entities}:
                        continue
                    source = next(
                        e for e in stmt_entities if e.name.lower() == source_name
                    )
                    target = next(
                        e for e in stmt_entities if e.name.lower() == target_name
                    )
                    triplets.append(
                        TripletData(
                            subject_name=source.name,
                            subject_id=source.entity_idx,
                            predicate=str(raw_rel.get("relation_type") or "related_to"),
                            predicate_id=raw_rel.get("relation_type_id"),
                            predicate_surface=str(
                                raw_rel.get("relation_type_surface") or ""
                            ),
                            predicate_description=str(
                                raw_rel.get("relation_type_description") or ""
                            ),
                            object_name=target.name,
                            object_id=target.entity_idx,
                        )
                    )
                speaker = str(raw.get("speaker") or chunk.speaker or "user")
                is_permanent = False
                if speaker == "user":
                    try:
                        is_permanent = match_statement_permanent(
                            target_content=chunk.content, statement_text=text
                        ).matched
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Permanent rule matching failed in legacy path: %s", exc
                        )
                statements.append(
                    StatementData(
                        id=uuid.uuid4().hex,
                        chunk_id=chunk.id,
                        end_user_id=dialog.end_user_id,
                        statement=text,
                        speaker=speaker,
                        stmt_type=str(raw.get("stmt_type") or "FACT"),
                        temporal_info=temporal,
                        temporal_validity=TemporalValidityRange(
                            valid_at=str(valid_at) if valid_at else None,
                            invalid_at=str(invalid_at) if invalid_at else None,
                        ),
                        has_unsolved_reference=bool(
                            raw.get("has_unsolved_reference")
                        ),
                        is_permanent=is_permanent,
                        dialog_at=chunk.dialog_at,
                        triplet_extraction_info=TripletExtractionInfo(
                            entities=stmt_entities, triplets=triplets
                        ),
                    )
                )
            chunk.statements = statements
            del payload

    # ── pre-store steps (API WritePipeline._store) ──────────────────────

    def _clean_cross_role_aliases(
        self, payload: WriteGraphPayload, command: MemoryGraphWriteCommand
    ) -> None:
        try:
            external: set[str] = set()
            if command.entity_nodes and self.assistant_alias_fetcher is not None:
                eu_id = command.entity_nodes[0].end_user_id
                if eu_id:
                    external = self.assistant_alias_fetcher(eu_id)
            clean_cross_role_aliases(command.entity_nodes, external)
        except Exception as exc:  # noqa: BLE001 - alias cleanup must not fail
            logger.warning("cross-role alias cleanup failed: %s", exc)

    def _assign_permanent_slots(
        self, payload: WriteGraphPayload, statement_nodes: Sequence[StatementNode]
    ) -> None:
        candidates = [
            node for node in statement_nodes if bool(getattr(node, "is_permanent", False))
        ]
        if not candidates or self.permanent_memory is None:
            return
        try:
            used = self.permanent_memory.count_used(payload.end_user_id)
            assigned = self.permanent_memory.assign(
                payload.end_user_id, statement_nodes, used=used
            )
            logger.info(
                "Permanent-memory slots assigned: end_user=%s assigned=%d "
                "candidates=%d degraded=%d",
                payload.end_user_id,
                assigned,
                len(candidates),
                len(candidates) - assigned,
            )
        except Exception as exc:  # noqa: BLE001
            for node in statement_nodes:
                if bool(getattr(node, "is_permanent", False)):
                    node.is_permanent = False
            logger.error(
                "Permanent-memory allocation failed; candidates degraded to normal memory: "
                "end_user=%s error=%s",
                payload.end_user_id,
                exc,
                exc_info=True,
            )

    # ── Step 3.4 / 4.1 emotion hand-shake ───────────────────────────────

    def _inherit_fast_write_emotion(
        self, payload: WriteGraphPayload, command: MemoryGraphWriteCommand
    ) -> None:
        if self.emotions is None or not self.emotion_enabled:
            return
        if not command.statement_nodes:
            return
        chunk_to_dialog = {chunk.id: chunk.dialog_id for chunk in command.chunk_nodes}
        dialogue_ids = sorted(
            {
                chunk_to_dialog[node.chunk_id]
                for node in command.statement_nodes
                if node.speaker == "user"
                and node.chunk_id in chunk_to_dialog
                and is_inheritable_dialogue_id(chunk_to_dialog[node.chunk_id])
            }
        )
        if not dialogue_ids:
            return
        try:
            fetched = self.emotions.fetch(
                end_user_id=payload.end_user_id, dialogue_ids=dialogue_ids
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "fast-write emotion read failed: end_user=%s error=%s",
                payload.end_user_id,
                exc,
            )
            return
        try:
            inherited = apply_inherited_emotions(
                command.statement_nodes, command.chunk_nodes, fetched.rows
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("emotion inheritance degraded: error=%s", exc)
            return
        if inherited:
            logger.info(
                "inherited fast-write emotion: end_user=%s statements=%s dialogues=%s",
                payload.end_user_id,
                inherited,
                len(fetched.rows),
            )
        elif fetched.reason is not None:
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
            except Exception as exc:  # noqa: BLE001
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

    # ── Step 5: summaries (API memory_summary_generation) ───────────────

    def _start_summary_branch(
        self,
        chunked_dialogs: list[DialogData],
        language: str,
    ) -> _SummaryRun | None:
        """Start per-chunk summary calls concurrently with extraction."""

        if self.summaries is None:
            return None
        targets = [
            (dialog, chunk)
            for dialog in chunked_dialogs
            for chunk in dialog.chunks
        ]
        if not targets:
            return None
        executor = ThreadPoolExecutor(
            max_workers=len(targets), thread_name_prefix="graph-summary"
        )
        futures: list[tuple[DialogData, Any, Future]] = []
        try:
            for dialog, chunk in targets:
                futures.append(
                    (
                        dialog,
                        chunk,
                        executor.submit(
                            self._summarize_chunk,
                            dialog,
                            chunk,
                            language,
                        ),
                    )
                )
        except BaseException:
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        return _SummaryRun(futures=futures, executor=executor)

    def _summarize_chunk(
        self,
        dialog: DialogData,
        chunk: Any,
        language: str,
    ) -> Any | None:
        if self.summaries is None:
            return None
        try:
            return self.summaries.summarize(
                dialogue_id=dialog.id,
                chunk_id=chunk.id,
                content=chunk.content,
                end_user_id=dialog.end_user_id,
                run_id=dialog.run_id,
                config_id=str(dialog.config_id or ""),
                language=language,
                ref_id=dialog.ref_id,
            )
        except Exception as exc:  # noqa: BLE001 - derived data
            logger.warning(
                "chunk summary failed: dialogue=%s chunk=%s error=%s",
                dialog.id,
                chunk.id,
                exc,
            )
            return None

    def _cancel_summary_branch(self, run: _SummaryRun | None) -> None:
        if run is None:
            return
        for _dialog, _chunk, future in run.futures:
            future.cancel()
        run.executor.shutdown(wait=False, cancel_futures=True)

    def _write_summaries(
        self,
        *,
        payload: WriteGraphPayload,
        dialog: DialogData,
        summary_run: _SummaryRun | None,
    ) -> None:
        if summary_run is None:
            return
        summaries = []
        try:
            for _summary_dialog, chunk, future in summary_run.futures:
                try:
                    summary = future.result()
                except Exception as exc:  # noqa: BLE001 - derived data
                    logger.warning(
                        "chunk summary failed: dialogue=%s chunk=%s error=%s",
                        dialog.id,
                        chunk.id,
                        exc,
                    )
                    continue
                if summary is not None:
                    summaries.append(summary)
        finally:
            summary_run.executor.shutdown(wait=True)
        if not summaries:
            return
        try:
            result = self.store.write_summaries(summaries)
        except OutboxEnqueueError:
            # API parity: the summary graph committed; a failed projection
            # enqueue must surface to the caller for compensation.
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "memory summary step failed: dialogue=%s error=%s", dialog.id, exc
            )
            return
        label = _LABEL_FOR_KEY[MemoryNodeType.MEMORY_SUMMARY.value]
        summary_ids = (getattr(result, "node_ids", {}) or {}).get(
            MemoryNodeType.MEMORY_SUMMARY.value, []
        )
        self._publish_events(
            [(label, node_id, "upsert") for node_id in dict.fromkeys(summary_ids)]
        )
        self._replace_dialogue_display(payload=payload, summaries=summaries)

    # ── API Step 4 / Step 5 PostgreSQL & Redis side effects ─────────────

    def _update_activity_stats(self, command: Any, workspace_id: str) -> bool:
        if self.stats_cache is None:
            return False
        stats = {
            "chunk_count": len(command.chunk_nodes),
            "statements_count": len(command.statement_nodes),
            "triplet_entities_count": len(command.entity_nodes),
            "triplet_relations_count": len(command.entity_edges),
            "temporal_count": 0,
        }
        try:
            return bool(
                self.stats_cache.set_activity_stats(
                    workspace_id=workspace_id, stats=stats
                )
            )
        except Exception as exc:  # noqa: BLE001 - stats are secondary data
            logger.warning("[Stats] Redis 统计缓存写入异常（不影响主流程）: %s", exc)
            return False

    def _rollback_activity_stats(self, workspace_id: str) -> None:
        if self.stats_cache is None:
            return
        try:
            self.stats_cache.delete_activity_stats(workspace_id=workspace_id)
            logger.info(
                "[Stats] Neo4j 写入失败，已回滚 Redis 统计缓存: workspace_id=%s",
                workspace_id,
            )
        except Exception as exc:  # noqa: BLE001 - keep original store failure
            logger.warning("[Stats] 回滚统计缓存失败（不影响异常传播）: %s", exc)

    def _write_engine_display_events(
        self, payload: WriteGraphPayload, command: Any
    ) -> None:
        if self.engine_display is None:
            return
        try:
            events = build_write_engine_display_events(command)
            if not events:
                return
            self.engine_display.save_events(
                end_user_id=payload.end_user_id,
                events=events,
            )
        except Exception as exc:  # noqa: BLE001 - display is best effort
            logger.warning(
                "[EngineDisplay] 引擎展示 PG 写入异常（不影响主流程）: %s",
                exc,
                exc_info=True,
            )

    def _replace_dialogue_display(
        self,
        *,
        payload: WriteGraphPayload,
        summaries: Sequence[Any],
    ) -> None:
        if self.display_records is None:
            return
        workspace_id = (
            str(
                getattr(self.memory_config, "workspace_id", "")
                or payload.workspace_id
                or ""
            )
            or None
        )
        try:
            self.display_records.replace_dialogue_with_summaries(
                summaries=summaries,
                end_user_id=payload.end_user_id,
                workspace_id=workspace_id,
            )
        except Exception as exc:  # noqa: BLE001 - display is best effort
            logger.warning(
                "[MemoryDisplayRecord] PG 展示记录写入异常（不影响主流程）: %s",
                exc,
                exc_info=True,
            )


__all__ = ["GraphWritePipeline"]