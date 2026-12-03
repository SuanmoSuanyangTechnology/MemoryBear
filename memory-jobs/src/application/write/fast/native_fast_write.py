"""Run one fast-write unit with the model service and Neo4j."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from src.application.ports.shared.embedding_model_factory import EmbeddingModelFactory
from src.application.write.fast.errors import FastWriteRejected
from src.application.write.fast.fast_write import (
    FastWriteMemoryUseCase,
    FastWriteRequest,
    FastWriteResult,
)
from src.application.write.fast.scene_boundary import (
    CONTINUE,
    SceneThresholds,
    build_context,
    resolve_decision,
)
from src.common.dialogue_time import to_naive_utc
from src.domain.shared.ids import ModelConfigId, TenantId

logger = logging.getLogger(__name__)


def _text(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise FastWriteRejected(f"{field} is required")
    return text


class NativeFastWriteExecutor:
    """Execute the fast path entirely in this worker."""

    #: API parity: the fast pipeline caps one embedding call at 15 seconds.
    EMBED_TIMEOUT_SECONDS = 15

    def __init__(
        self,
        dialogue_writer: Any,
        emotion: Any | None = None,
        backfill: Any | None = None,
        activity: Any | None = None,
        scene_store: Any | None = None,
        scene_predict: Any | None = None,
        scene_dispatcher: Any | None = None,
        config_reader: Any | None = None,
    ) -> None:
        self._dialogue_writer = dialogue_writer
        self._emotion = emotion
        self._backfill = backfill
        self._activity = activity
        self._scene_store = scene_store
        self._scene_predict = scene_predict
        self._scene_dispatcher = scene_dispatcher
        # A queued fast write must see the config as it is now, not a producer
        # snapshot: emotion/scene switches are read here by config_id.
        self._config_reader = config_reader

    def execute(
        self, payload: Mapping[str, Any], *, embedding_factory: EmbeddingModelFactory
    ) -> FastWriteResult:
        target = payload.get("target_message")
        if not isinstance(target, Mapping):
            target = {}
        memory_config_id = _text(
            target.get("config_id") or payload.get("config_id"), "config_id"
        )
        tenant_id = self._tenant_id(payload, target, memory_config_id)
        # API parity: the fast task loads the config at execution time, so a
        # model swapped while the unit was queued is the one that runs. The
        # producer's snapshot stays as the fallback for payload-only callers and
        # for a config row that was already gone at admission.
        embedding_config = (
            self._config_embedding(memory_config_id)
            or target.get("embedding_model_config_id")
            or payload.get("embedding_model_config_id")
        )
        if not tenant_id or not embedding_config:
            # Fail closed: without a valid vector space we refuse to write a
            # half-shaped node (matches the graph path's contract).
            raise FastWriteRejected(
                "tenant_id and embedding_model_config_id are required for fast write"
            )
        embedding_config_id = ModelConfigId(uuid.UUID(str(embedding_config)))
        tenant = TenantId(uuid.UUID(str(tenant_id)))
        embedding = embedding_factory.embedding_model(
            embedding_config_id,
            tenant,
            timeout_seconds=self.EMBED_TIMEOUT_SECONDS,
        )

        def embed_one(text: str):
            return embedding.embed_query(text) or None

        created_at = to_naive_utc(
            str(target.get("dialog_at") or payload.get("dispatch_at") or "")
        ) or datetime.now(UTC).replace(tzinfo=None)
        request = FastWriteRequest(
            end_user_id=_text(payload.get("end_user_id"), "end_user_id"),
            config_id=memory_config_id,
            workspace_id=_text(payload.get("workspace_id"), "workspace_id"),
            content=str(target.get("content") or ""),
            message_seq=int(payload.get("message_seq") or target.get("message_seq") or 0),
            source=str(payload.get("source") or ""),
            language=str(payload.get("language") or "zh"),
            created_at=created_at,
            conversation_id=str(payload.get("conversation_id") or ""),
            message_id=str(target.get("original_message_id") or ""),
            # API parity: the scene boundary is keyed by the ``memory_messages``
            # row id (``SceneBoundaryService.prepare_context`` receives
            # ``memory_message_id``), not by the reply-path message id used for
            # the emotion cache.
            memory_message_id=str(
                target.get("memory_message_id") or payload.get("memory_message_id") or ""
            ),
            emotion_enabled=self._emotion_enabled(memory_config_id),
        )
        use_case = FastWriteMemoryUseCase(
            embed=embed_one,
            write=self._dialogue_writer.merge,
            classify_emotion=(
                self._emotion.classify if self._emotion is not None else None
            ),
            backfill_emotions=(
                (
                    lambda end_user_id, dialogue_id, emotion, score: self._backfill.backfill(
                        end_user_id=end_user_id,
                        dialogue_id=dialogue_id,
                        emotion=emotion,
                        emotion_score=score,
                    )
                )
                if self._backfill is not None
                else None
            ),
            project_activity=(
                (
                    lambda end_user_id, dialogue_id, workspace_id: self._activity.project(
                        end_user_id=end_user_id,
                        dialogue_id=dialogue_id,
                        workspace_id=workspace_id,
                    )
                )
                if self._activity is not None
                else None
            ),
            language=request.language,
        )
        result = use_case.execute(request)
        # API parity: a dropped message still records a scene boundary. The API's
        # fast pipeline returns ``direct_decision or CONTINUE`` for drops and the
        # task persists it; skipping it here would change the scene turn counts
        # used by later messages.
        dropped = result.status != "WRITTEN"
        scene, summary_task_id = self._scene(request, payload, dropped=dropped)
        if scene is not None or summary_task_id:
            import dataclasses

            result = dataclasses.replace(
                result, scene_decision=scene, scene_summary_task_id=summary_task_id
            )
        return result

    def _tenant_id(
        self, payload: Mapping[str, Any], target: Mapping[str, Any], config_id: str
    ) -> str:
        """Payload first, config lookup second (the producer may omit it)."""

        value = payload.get("tenant_id") or target.get("tenant_id")
        if value:
            return str(value)
        if self._config_reader is None:
            return ""
        try:
            return str(self._config_reader.tenant_id(config_id) or "")
        except Exception as exc:  # noqa: BLE001 - a config read must not fail a write
            logger.warning("fast write tenant lookup failed: %s", exc)
            return ""

    def _emotion_enabled(self, config_id: str) -> bool:
        """Read the emotion switch from the config; a read failure means off."""

        if self._config_reader is None:
            return False
        try:
            return bool(self._config_reader.settings(config_id).emotion_enabled)
        except Exception as exc:  # noqa: BLE001 - a config read must not fail a write
            logger.warning("fast write emotion switch read failed: %s", exc)
            return False

    def _config_embedding(self, config_id: str) -> str:
        """The embedding model the config resolves to *now*, or ``""``."""

        if self._config_reader is None:
            return ""
        slots = getattr(self._config_reader, "workspace_models", None)
        if slots is None:
            return ""
        try:
            value = slots(config_id).embedding
        except Exception as exc:  # noqa: BLE001 - fall back to the payload snapshot
            logger.warning("fast write embedding slot read failed: %s", exc)
            return ""
        return str(value).strip() if value else ""

    def _scene_thresholds(self, config_id: str, payload: Mapping[str, Any]):
        """Config-derived thresholds, falling back to the payload in tests."""

        if self._config_reader is not None:
            try:
                settings = self._config_reader.settings(config_id)
                return SceneThresholds(
                    history_window_size=settings.scene_history_window_size,
                    idle_timeout_seconds=settings.scene_idle_timeout_seconds,
                    max_turns=settings.scene_max_turns,
                    min_turns=settings.scene_min_turns,
                    continuity_threshold=settings.scene_threshold,
                )
            except Exception as exc:  # noqa: BLE001 - degrade to payload/defaults
                logger.warning("fast write scene config read failed: %s", exc)
        raw_config = dict(payload.get("scene_config") or {})
        if not raw_config:
            return None
        return SceneThresholds(
            history_window_size=int(raw_config.get("history_window_size", 10)),
            idle_timeout_seconds=int(raw_config.get("idle_timeout_seconds", 3600)),
            max_turns=int(raw_config.get("max_turns", 10)),
            min_turns=int(raw_config.get("min_turns", 1)),
            continuity_threshold=float(raw_config.get("threshold", 0.5)),
        )

    def _scene(self, request, payload, *, dropped: bool = False):
        """Resolve and persist the scene boundary, then trigger the summary."""
        if self._scene_store is None:
            return None, None
        thresholds = self._scene_thresholds(request.config_id, payload)
        if thresholds is None:
            return None, None
        message_id = request.memory_message_id
        if not message_id:
            return None, None
        try:
            raw = self._scene_store.load(
                end_user_id=request.end_user_id,
                message_id=message_id,
                history_window_size=thresholds.history_window_size,
            )
        except Exception as exc:
            logger.warning("scene context load failed: %s", exc)
            return None, None
        if raw is None:
            return None, None
        context = build_context(
            raw,
            end_user_id=request.end_user_id,
            message_id=message_id,
            thresholds=thresholds,
        )
        if dropped:
            # API parity: a dropped message never calls the BERT branch; it
            # records the synchronous rule's verdict or ``CONTINUE``.
            decision = context.direct_decision or CONTINUE
        else:
            predict = (
                (lambda history, current: self._scene_predict.predict(history, current))
                if self._scene_predict is not None
                else None
            )
            decision = resolve_decision(context, thresholds=thresholds, predict=predict)
        if not decision:
            return None, None
        persisted = decision
        try:
            persisted = (
                self._scene_store.save_boundary(
                    end_user_id=request.end_user_id,
                    message_id=message_id,
                    decision=decision,
                )
                or decision
            )
        except Exception as exc:
            logger.warning("scene boundary save failed: %s", exc)
        task_id = self._dispatch_scene_summary(context, request, persisted, message_id)
        return decision, task_id

    def _dispatch_scene_summary(self, context, request, persisted, message_id):
        """Same trigger as the API: claim the SHIFTED start, then enqueue summary."""
        previous = context.previous_shifted_message_id
        if persisted != "SHIFTED" or not previous or self._scene_dispatcher is None:
            return None
        try:
            claimed = self._scene_store.claim_summary(
                end_user_id=request.end_user_id, scene_start_message_id=previous
            )
        except Exception as exc:
            logger.warning("scene summary claim failed: %s", exc)
            return None
        if not claimed:
            return None
        try:
            return self._scene_dispatcher.dispatch(
                end_user_id=request.end_user_id,
                config_id=request.config_id,
                scene_start_message_id=previous,
                close_before_message_id=message_id,
            )
        except Exception as exc:
            logger.warning("scene summary dispatch failed, releasing claim: %s", exc)
            try:
                self._scene_store.release_summary_claim(
                    end_user_id=request.end_user_id,
                    scene_start_message_id=previous,
                )
            except Exception as release_exc:
                logger.warning("scene summary claim release failed: %s", release_exc)
            return None


__all__ = ["NativeFastWriteExecutor"]