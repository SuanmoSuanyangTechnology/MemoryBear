"""One fast-write unit executed in memory-jobs.

Ports the API's ``FastWritePipeline`` core: clean -> embedding/emotion/scene in
parallel -> MERGE one ``:Dialogue`` node. Product semantics stay "1 user message
-> 1 Dialogue node, no chunking, no extraction"; failures to embed degrade to
``None`` exactly like the API path, so the MERGE shape never changes.

The API's fast task adds scene-boundary prediction, BERT emotion enrichment,
activity projection and statement-emotion backfill around this core; the
executor (:mod:`native_fast_write`) wires those the same way.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from redbear_model.errors import RemoteInvokeCancelledError

from src.application.write.dialogue_ids import build_dialogue_id
from src.application.write.fast.scene_boundary import LLM_FALLBACK_FAILED_CONTINUE

logger = logging.getLogger(__name__)

CONTENT_WARN_THRESHOLD = 8_000

#: API parity: the fast pipeline's per-branch wall-clock budgets. Embedding and
#: scene prediction degrade exactly like the API's ``asyncio.wait_for`` guards;
#: the emotion budget's configured default lives in ``JobsSettings`` and is
#: forwarded by the executor.
EMBED_TIMEOUT_SECONDS = 15.0
EMOTION_TIMEOUT_SECONDS = 3.0
SCENE_TIMEOUT_SECONDS = 5.0

#: The classifier enforces the shared emotion budget (GPUStack plus fallback)
#: itself. This guard only reclaims a branch thread that outlived it - a
#: blocking fallback call cannot be cancelled - so it must never fire first and
#: truncate a result the classifier was about to return.
EMOTION_TIMEOUT_GRACE_SECONDS = 0.5

#: Punctuation-only content carries no memory and is dropped before embedding.
_PUNCT_PATTERN = re.compile(
    r"^[\s.,!?;:'\"()\[\]{}。，！？；：''""（）【】《》…—-]+$"
)

WRITE_STATUS = "WRITTEN"
DROPPED_STATUS = "DROPPED"

NORMAL_WRITE_MODE = "normal"

#: ``langid`` lazily builds its global identifier on the first ``classify``.
#: The API runs it from a single-threaded worker; this service uses a thread
#: pool, so the one-time load is serialized instead of letting a burst of
#: messages each rebuild the model.
_LANGID_LOCK = threading.Lock()


def _ensure_langid_loaded() -> None:
    import langid.langid as langid_module

    if langid_module.identifier is None:
        with _LANGID_LOCK:
            if langid_module.identifier is None:
                langid_module.load_model()


def is_punct_only(text: str) -> bool:
    return bool(_PUNCT_PATTERN.fullmatch(text))


def detect_language(text: str, fallback: str) -> str:
    """API parity: ``langid`` overrides the language only for zh/en.

    The API's ``FastWritePipeline._clean`` updates its pipeline language this
    way; any other detection result keeps the caller's value. The Dialogue node
    has no language field, so today this only keeps the request faithful for
    downstream consumers.
    """

    if not text:
        return fallback
    import langid

    _ensure_langid_loaded()
    detected = langid.classify(text)[0]
    return detected if detected in ("zh", "en") else fallback


def should_backfill_on_fast_side(
    previous_write_mode: str | None,
    previous_emotion: object,
    previous_emotion_score: object,
    emotion: object,
    emotion_score: object,
) -> bool:
    """The API's hand-shake predicate: backfill only a normal node that had none.

    A fast write that arrives after the normal pipeline already wrote the
    Dialogue must not rewrite the content, but it may fill the Statement
    emotions the normal write could not compute — only when the node was
    ``normal`` before this write, carried no emotion then (the API treats a
    missing code *or* a missing score as "none"), and this write produced a
    real classification result.
    """

    return (
        previous_write_mode == NORMAL_WRITE_MODE
        and (previous_emotion is None or previous_emotion_score is None)
        and emotion is not None
        and emotion_score is not None
    )


@dataclass(frozen=True, slots=True)
class FastWriteRequest:
    """Everything one fast-write unit needs, already validated by the executor."""

    end_user_id: str
    config_id: str
    workspace_id: str
    content: str
    message_seq: int
    source: str
    language: str
    created_at: datetime
    conversation_id: str = ""
    #: ``memory_messages.original_message_id`` — the emotion-cache key (the API's
    #: ``user_message_id`` on the reply path), *not* the row id.
    message_id: str = ""
    #: ``memory_messages.id`` — the scene-boundary key the API's fast task uses.
    memory_message_id: str = ""
    emotion_enabled: bool = False


@dataclass(frozen=True, slots=True)
class FastWriteResult:
    status: str
    dialog_id: str = ""
    drop_reason: str = ""
    embedded: bool = False
    emotion_backfilled: int = 0
    activity_projected: bool = False
    scene_decision: str | None = None
    scene_summary_task_id: str | None = None
    stages: tuple[str, ...] = ()
    #: Whether this attempt actually wrote the Dialogue content/vector (false
    #: when a concurrent normal write already owns the node). Internal alert
    #: gating; not part of the task response payload.
    content_written: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "dialog_id": self.dialog_id,
            "drop_reason": self.drop_reason,
            "embedded": self.embedded,
            "emotion_backfilled": self.emotion_backfilled,
            "activity_projected": self.activity_projected,
            "scene_decision": self.scene_decision,
            "scene_summary_task_id": self.scene_summary_task_id,
            "stages": list(self.stages),
        }


class FastWriteMemoryUseCase:
    """Clean, embed and MERGE the Dialogue node for one message."""

    def __init__(
        self,
        *,
        embed: Callable[[str], list[float] | None],
        write: Callable[[dict[str, Any]], Any],
        classify_emotion: Callable[[str, str], Any] | None = None,
        backfill_emotions: Callable[..., int] | None = None,
        project_activity: Callable[[str, str, str], bool] | None = None,
        embed_timeout_seconds: float = EMBED_TIMEOUT_SECONDS,
        emotion_timeout_seconds: float = EMOTION_TIMEOUT_SECONDS,
        scene_timeout_seconds: float = SCENE_TIMEOUT_SECONDS,
    ) -> None:
        self._embed = embed
        self._write = write
        self._classify_emotion = classify_emotion
        self._backfill_emotions = backfill_emotions
        self._project_activity = project_activity
        self._embed_timeout = embed_timeout_seconds
        self._emotion_timeout = emotion_timeout_seconds
        self._scene_timeout = scene_timeout_seconds

    def execute(
        self,
        request: FastWriteRequest,
        *,
        scene_decision: Callable[[], str | None] | None = None,
    ) -> FastWriteResult:
        content, drop_reason = self._clean(request.content)
        if drop_reason:
            logger.info(
                "fast write dropped reason=%s end_user=%s seq=%s",
                drop_reason,
                request.end_user_id,
                request.message_seq,
            )
            return FastWriteResult(status=DROPPED_STATUS, drop_reason=drop_reason)

        # API parity: the API's ``_clean`` also detects zh/en with langid and
        # updates the pipeline language; any other result keeps the caller's.
        request = replace(request, language=detect_language(content, request.language))

        # API parity: embedding, emotion and the scene BERT call run concurrently,
        # each under the API's own wall-clock budget. A branch that exceeds its
        # budget degrades (embedding -> None, emotion -> (None, None), scene ->
        # LLM_FALLBACK_FAILED_CONTINUE) instead of holding the fast-write unit.
        started_at = time.monotonic()
        pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="fast-write")
        try:
            futures = {
                "embedding": pool.submit(self._embedding, content),
                "emotion": pool.submit(self._emotion, request, content),
            }
            budgets = {
                "embedding": self._embed_timeout,
                "emotion": self._emotion_timeout,
            }
            if scene_decision is not None:
                futures["scene"] = pool.submit(scene_decision)
                budgets["scene"] = self._scene_timeout
            collected = self._collect(
                futures,
                {name: started_at + budget for name, budget in budgets.items()},
                budgets,
                request,
            )
        finally:
            # A timed-out branch keeps running until its own HTTP timeout fires;
            # waiting for it here would defeat the wall-clock budget.
            pool.shutdown(wait=False, cancel_futures=True)
        embedding = collected.get("embedding")
        emotion, emotion_score = collected.get("emotion", (None, None))
        decision = collected.get("scene")

        dialog_id = build_dialogue_id(
            request.conversation_id,
            request.message_seq,
            request.source,
            request.end_user_id,
        )
        dialogue = self._build_dialogue(
            request, content, embedding, dialog_id, emotion, emotion_score
        )
        try:
            previous = self._write(dialogue)
        except Exception as exc:
            state = getattr(exc, "dialogue_write_state", None)
            if isinstance(state, Mapping):
                # The primary write committed before the projection failed; let
                # the executor know whether this attempt lacked an embedding.
                exc.embedding_missing = embedding is None  # type: ignore[attr-defined]
            raise
        # Default to False: a missing pre-write state means the write result is
        # unknown, so never claim the Dialogue content/vector was written.
        content_written = False
        if isinstance(previous, Mapping):
            wrote = previous.get("content_written")
            if isinstance(wrote, bool):
                content_written = wrote
        backfilled = self._backfill(request, dialogue, previous, emotion, emotion_score)
        projected = False
        if self._project_activity is not None:
            try:
                projected = self._project_activity(
                    request.end_user_id, dialogue["id"], request.workspace_id
                )
            except Exception as exc:  # noqa: BLE001 - Neo4j result is already durable
                logger.warning("fast write activity projection failed: %s", exc)
        return FastWriteResult(
            status=WRITE_STATUS,
            dialog_id=dialog_id,
            embedded=embedding is not None,
            emotion_backfilled=backfilled,
            activity_projected=bool(projected),
            scene_decision=decision,
            stages=("clean", "embed", "emotion", "scene", "merge"),
            content_written=content_written,
        )

    def _collect(
        self,
        futures: Mapping[str, Any],
        deadlines: Mapping[str, float],
        budgets: Mapping[str, float],
        request: FastWriteRequest,
    ) -> dict[str, Any]:
        """Read every branch, degrading the ones that miss their wall-clock budget.

        This mirrors the API's per-branch ``asyncio.wait_for``: a branch still
        running at its deadline is abandoned with the API's degradation value,
        while completed branches (and their real exceptions) are still read, so
        no future is left with an unread exception.
        """

        collected: dict[str, Any] = {}
        first_error: Exception | None = None
        pending = dict(futures)
        while pending:
            now = time.monotonic()
            for name in [name for name in pending if deadlines[name] <= now]:
                logger.warning(
                    "fast write %s timed out, degrading: budget=%.1fs end_user=%s seq=%s",
                    name,
                    budgets[name],
                    request.end_user_id,
                    request.message_seq,
                )
                collected[name] = self._timed_out_result(name)
                del pending[name]
            if not pending:
                break
            next_deadline = min(deadlines[name] for name in pending)
            wait(
                list(pending.values()),
                timeout=max(0.0, next_deadline - time.monotonic()),
            )
            for name, future in list(pending.items()):
                if not future.done():
                    continue
                try:
                    collected[name] = future.result()
                except Exception as exc:  # noqa: BLE001 - re-raised after all settle
                    if first_error is None:
                        first_error = exc
                del pending[name]
        if first_error is not None:
            raise first_error
        return collected

    @staticmethod
    def _timed_out_result(name: str) -> Any:
        """The API's degradation value for one timed-out branch."""

        if name == "embedding":
            return None
        if name == "emotion":
            return (None, None)
        # The scene branch missed its whole wall clock. Its fallback runs inside
        # that same budget, so the cause is unknown - a hung BERT and a hung
        # fallback both land here. The API reports this case as the fallback
        # sentinel too (its fallback starts after the deadline has expired and
        # gives up at once), so both sides agree instead of blaming BERT, which
        # may well have answered.
        return LLM_FALLBACK_FAILED_CONTINUE

    def _backfill(
        self,
        request: FastWriteRequest,
        dialogue: dict[str, Any],
        previous: Mapping[str, Any] | None,
        emotion: str | None,
        emotion_score: float | None,
    ) -> int:
        if self._backfill_emotions is None:
            return 0

        state = previous if isinstance(previous, Mapping) else None
        prev_mode = state.get("write_mode") if state else None
        prev_emotion = state.get("emotion") if state else None
        prev_score = state.get("emotion_score") if state else None
        if prev_mode != NORMAL_WRITE_MODE:
            return 0
        if prev_emotion is not None and prev_score is not None:
            # API parity: a redelivery reuses the decision already committed on
            # the Dialogue and only resumes the projections Neo4j marked; it
            # never rewrites a Statement emotion.
            return self._run_backfill(
                request,
                dialogue,
                prev_emotion,
                prev_score,
                project_only=True,
            )
        if not should_backfill_on_fast_side(
            prev_mode, prev_emotion, prev_score, emotion, emotion_score
        ):
            return 0
        return self._run_backfill(
            request, dialogue, emotion, emotion_score, project_only=False
        )

    def _run_backfill(
        self,
        request: FastWriteRequest,
        dialogue: dict[str, Any],
        emotion: Any,
        emotion_score: Any,
        *,
        project_only: bool,
    ) -> int:
        try:
            return self._backfill_emotions(
                request.end_user_id,
                dialogue["id"],
                emotion,
                emotion_score,
                project_only=project_only,
            )
        except Exception as exc:  # noqa: BLE001 - the fast result must survive
            logger.warning(
                "fast write emotion backfill failed: dialogue_id=%s error_type=%s",
                dialogue["id"], type(exc).__name__,
            )
            return 0

    def _emotion(
        self, request: FastWriteRequest, content: str
    ) -> tuple[str | None, float | None]:
        if not (self._classify_emotion and request.emotion_enabled):
            return None, None
        try:
            result = self._classify_emotion(content, request.message_id)
        except RemoteInvokeCancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - degrade, never fail the write
            logger.warning(
                "fast write emotion failed: mid=%s error_type=%s",
                request.message_id, type(exc).__name__,
            )
            return None, None
        if result is None:
            return None, None
        return result.emotion, result.emotion_score

    def _clean(self, content: str) -> tuple[str, str]:
        """The API's drop rules: empty -> ``empty``, blank/punctuation -> ``punct_only``."""

        if not content:
            return "", "empty"
        cleaned = content.strip()
        if not cleaned or is_punct_only(cleaned):
            return "", "punct_only"
        if len(cleaned) > CONTENT_WARN_THRESHOLD:
            logger.warning(
                "fast write content exceeds warn threshold: text_len=%s threshold=%s",
                len(cleaned),
                CONTENT_WARN_THRESHOLD,
            )
        return cleaned, ""

    def _embedding(self, content: str) -> list[float] | None:
        try:
            vector = self._embed(content)
        except Exception as exc:  # noqa: BLE001 - degrade, never drop the memory
            logger.warning(
                "fast write embedding failed, degrading to None: text_len=%s error=%s",
                len(content),
                exc,
            )
            return None
        if not vector:
            logger.warning(
                "fast write embedding returned empty result, degrading to None: "
                "text_len=%s",
                len(content),
            )
            return None
        return list(vector)

    def _build_dialogue(
        self,
        request: FastWriteRequest,
        content: str,
        embedding: list[float] | None,
        dialog_id: str,
        emotion: str | None = None,
        emotion_score: float | None = None,
    ) -> dict[str, Any]:
        return {
            "id": dialog_id,
            "name": dialog_id,
            "content": content,
            "dialog_embedding": embedding,
            "ref_id": uuid.uuid4().hex,
            "end_user_id": request.end_user_id,
            "run_id": uuid.uuid4().hex,
            "created_at": request.created_at,
            "config_id": request.config_id,
            "write_mode": "fast",
            "emotion": emotion,
            "emotion_score": emotion_score,
        }


__all__ = [
    "CONTENT_WARN_THRESHOLD",
    "DROPPED_STATUS",
    "EMBED_TIMEOUT_SECONDS",
    "EMOTION_TIMEOUT_GRACE_SECONDS",
    "EMOTION_TIMEOUT_SECONDS",
    "FastWriteMemoryUseCase",
    "FastWriteRequest",
    "FastWriteResult",
    "SCENE_TIMEOUT_SECONDS",
    "WRITE_STATUS",
    "detect_language",
    "is_punct_only",
    "should_backfill_on_fast_side",
]
