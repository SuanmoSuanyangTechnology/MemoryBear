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
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from src.application.write.dialogue_ids import build_dialogue_id

logger = logging.getLogger(__name__)

CONTENT_WARN_THRESHOLD = 8_000

#: Punctuation-only content carries no memory and is dropped before embedding.
_PUNCT_PATTERN = re.compile(
    r"^[\s.,!?;:'\"()\[\]{}。，！？；：''""（）【】《》…—-]+$"
)

WRITE_STATUS = "WRITTEN"
DROPPED_STATUS = "DROPPED"

NORMAL_WRITE_MODE = "normal"


def is_punct_only(text: str) -> bool:
    return bool(_PUNCT_PATTERN.fullmatch(text))


def should_backfill_on_fast_side(
    previous_write_mode: str | None,
    previous_emotion: object,
    emotion: object,
    emotion_score: object,
) -> bool:
    """The API's hand-shake predicate: backfill only a normal node that had none.

    A fast write that arrives after the normal pipeline already wrote the
    Dialogue must not rewrite the content, but it may fill the Statement
    emotions the normal write could not compute — only when the node was
    ``normal`` before this write, carried no emotion then, and this write
    produced a real BERT result.
    """

    return (
        previous_write_mode == NORMAL_WRITE_MODE
        and previous_emotion is None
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
        backfill_emotions: Callable[[str, str, str, Any, Any], int] | None = None,
        project_activity: Callable[[str, str, str], bool] | None = None,
    ) -> None:
        self._embed = embed
        self._write = write
        self._classify_emotion = classify_emotion
        self._backfill_emotions = backfill_emotions
        self._project_activity = project_activity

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

        # API parity: embedding, emotion and the scene BERT call run concurrently;
        # all three complete before the Dialogue is merged.
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="fast-write") as pool:
            futures = {
                "embedding": pool.submit(self._embedding, content),
                "emotion": pool.submit(self._emotion, request, content),
            }
            if scene_decision is not None:
                futures["scene"] = pool.submit(scene_decision)
            # Wait for all three before reading any result; otherwise a raised
            # first future would leave the other futures' exceptions unread.
            wait(futures.values())
            collected: dict[str, Any] = {}
            first_error: Exception | None = None
            for name, future in futures.items():
                try:
                    collected[name] = future.result()
                except Exception as exc:  # noqa: BLE001 - re-raised below
                    if first_error is None:
                        first_error = exc
            if first_error is not None:
                raise first_error
            embedding = collected["embedding"]
            emotion, emotion_score = collected["emotion"]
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
        previous = self._write(dialogue)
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
        )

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
        if not should_backfill_on_fast_side(
            prev_mode, prev_emotion, emotion, emotion_score
        ):
            return 0
        try:
            return self._backfill_emotions(
                request.end_user_id, dialogue["id"], emotion, emotion_score
            )
        except Exception as exc:  # noqa: BLE001 - the fast result must survive
            logger.warning("fast write emotion backfill failed: %s", exc)
            return 0

    def _emotion(
        self, request: FastWriteRequest, content: str
    ) -> tuple[str | None, float | None]:
        if not (self._classify_emotion and request.emotion_enabled):
            return None, None
        try:
            result = self._classify_emotion(content, request.message_id)
        except Exception as exc:  # noqa: BLE001 - degrade, never fail the write
            logger.warning("fast write emotion failed: %s", exc)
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
        return list(vector) if vector else None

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
    "FastWriteMemoryUseCase",
    "FastWriteRequest",
    "FastWriteResult",
    "WRITE_STATUS",
    "is_punct_only",
    "should_backfill_on_fast_side",
]
