"""Run one fast-write unit with the model service and Neo4j."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from src.application.ports.shared.embedding_model_factory import EmbeddingModelFactory
from src.application.ports.shared.publishing import Priority, UnitPublisher
from src.application.ports.write.extraction_alert import ExtractionAlertReporter
from src.application.write.fast.errors import FastWriteRejected
from src.application.write.fast.fast_write import (
    EMOTION_TIMEOUT_GRACE_SECONDS,
    WRITE_STATUS,
    FastWriteMemoryUseCase,
    FastWriteRequest,
    FastWriteResult,
)
from src.application.write.fast.scene_boundary import (
    CONTINUE,
    SceneContext,
    SceneThresholds,
    build_context,
    resolve_decision,
)
from src.application.write.fast.scene_llm_fallback import predict_with_llm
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
    #: API parity: ``FastWritePipeline.SCENE_BOUNDARY_TIMEOUT_SEC``.
    SCENE_BOUNDARY_TIMEOUT_SECONDS = 5

    def __init__(
        self,
        dialogue_writer: Any,
        emotion: Any | None = None,
        backfill: Any | None = None,
        activity: Any | None = None,
        scene_store: Any | None = None,
        scene_predict: Any | None = None,
        scene_summary_publisher: UnitPublisher | None = None,
        config_reader: Any | None = None,
        emotion_total_timeout_seconds: float = 3.0,
        chat_models: Any | None = None,
        prompts: Any | None = None,
        scene_llm_timeout_seconds: float = 3.0,
        scene_llm_max_retries: int = 10,
        scene_total_timeout_seconds: float = 5.0,
        extraction_alerts: ExtractionAlertReporter | None = None,
    ) -> None:
        self._dialogue_writer = dialogue_writer
        self._emotion = emotion
        self._backfill = backfill
        self._activity = activity
        self._scene_store = scene_store
        self._scene_predict = scene_predict
        # The same publisher port every other scene-summary producer uses, so
        # the wire name, routing and priority stay in one adapter.
        self._scene_summary_publisher = scene_summary_publisher
        # A queued fast write must see the config as it is now, not a producer
        # snapshot: emotion/scene switches are read here by config_id.
        self._config_reader = config_reader
        # API parity: the fast task caps the whole emotion branch at
        # ``FAST_WRITE_EMOTION_TOTAL_TIMEOUT_SECONDS`` (tighter than the HTTP
        # client timeout), so a slow BERT degrades instead of stalling the unit.
        self._emotion_total_timeout_seconds = emotion_total_timeout_seconds
        # Scene-boundary LLM fallback: absent wiring keeps the API's BERT-only
        # degradation, so a deployment without a chat model is unchanged.
        self._chat_models = chat_models
        self._prompts = prompts
        self._scene_llm_timeout_seconds = scene_llm_timeout_seconds
        self._scene_llm_max_retries = scene_llm_max_retries
        # API parity: the scene branch's whole wall clock
        # (``FAST_WRITE_SCENE_TOTAL_TIMEOUT_SECONDS``), not just its own default.
        self._scene_timeout_seconds = scene_total_timeout_seconds
        # Best-effort extraction-failure alert reporter (enterprise build only).
        self._extraction_alerts = extraction_alerts

    def execute(
        self, payload: Mapping[str, Any], *, embedding_factory: EmbeddingModelFactory
    ) -> FastWriteResult:
        target = payload.get("target_message")
        if not isinstance(target, Mapping):
            target = {}
        memory_config_id = _text(
            target.get("config_id") or payload.get("config_id"), "config_id"
        )
        # API parity: the activity row's workspace comes from the config, not
        # from the task parameter (MemoryService ignores the latter). The
        # payload stays as a fallback for payload-only wiring.
        config_settings = self._config_settings(memory_config_id)
        workspace_id = str(
            getattr(config_settings, "workspace_id", None)
            or payload.get("workspace_id")
            or ""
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
        # API parity: the config loader validates the model (exists for this
        # tenant, still active) before the pipeline runs. A bad model fails the
        # unit instead of being degraded into a Dialogue without a vector.
        embedding_model_name = self._validate_embedding_model(
            memory_config_id, str(embedding_config)
        )
        # Only reuse a producer-supplied display name when it belongs to the
        # embedding model validated for this execution; a queued snapshot can be
        # stale after a model swap.
        queued_model_id = str(
            target.get("embedding_model_config_id")
            or payload.get("embedding_model_config_id")
            or ""
        )
        if (
            not embedding_model_name
            and queued_model_id
            and queued_model_id == str(embedding_config)
        ):
            embedding_model_name = str(
                target.get("embedding_model_name")
                or payload.get("embedding_model_name")
                or ""
            )
        try:
            embedding_config_id = ModelConfigId(uuid.UUID(str(embedding_config)))
            tenant = TenantId(uuid.UUID(str(tenant_id)))
        except (TypeError, ValueError) as exc:
            raise FastWriteRejected(
                "tenant_id and embedding_model_config_id must be UUIDs"
            ) from exc
        embedding = embedding_factory.embedding_model(
            embedding_config_id,
            tenant,
            timeout_seconds=self.EMBED_TIMEOUT_SECONDS,
        )

        def embed_one(text: str):
            # API parity: the fast pipeline embeds the full text as one document
            # (``aembed_documents``), so the shared embedding seam applies the
            # 5000-character document cap. ``embed_query`` is a retrieval API and
            # is deliberately not used here.
            vectors = embedding.embed_documents([text])
            return vectors[0] if vectors else None

        created_at = to_naive_utc(
            str(target.get("dialog_at") or payload.get("dispatch_at") or "")
        ) or datetime.now(UTC).replace(tzinfo=None)
        raw_content = target.get("content")
        if raw_content is None:
            content = ""
        elif not isinstance(raw_content, str):
            # The API's `_clean` would fail on a non-string; reject it here
            # deterministically instead of embedding its repr.
            raise FastWriteRejected("target_message.content must be a string")
        else:
            content = raw_content
        request = FastWriteRequest(
            end_user_id=_text(payload.get("end_user_id"), "end_user_id"),
            config_id=memory_config_id,
            workspace_id=workspace_id,
            content=content,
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
            emotion_enabled=bool(getattr(config_settings, "emotion_enabled", False)),
        )
        # API parity: the scene context is prepared before the pipeline runs, so
        # a scene-store failure fails the unit before Neo4j is touched. The API's
        # fast task only prepares it for a user message
        # (``target_message["role"] == "user"``); a non-user target must not
        # touch the scene store.
        prepared_scene = (
            self._prepare_scene(request, payload, config_settings)
            if str(target.get("role") or "") == "user"
            else None
        )
        # API parity: GPUStack and the LLM fallback share this budget, so the
        # fallback is built per unit and only invoked after GPUStack failed.
        emotion_fallback = self._emotion_fallback(memory_config_id, tenant_id)
        use_case = FastWriteMemoryUseCase(
            embed=embed_one,
            write=self._dialogue_writer.merge,
            classify_emotion=(
                (
                    lambda text, message_id: self._emotion.classify(
                        text, message_id, fallback=emotion_fallback
                    )
                )
                if self._emotion is not None
                else None
            ),
            backfill_emotions=(
                (
                    lambda end_user_id, dialogue_id, emotion, score, project_only=False: (
                        self._backfill.backfill(
                            end_user_id=end_user_id,
                            dialogue_id=dialogue_id,
                            emotion=emotion,
                            emotion_score=score,
                            project_only=project_only,
                        )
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
            embed_timeout_seconds=self.EMBED_TIMEOUT_SECONDS,
            # The classifier enforces the shared budget itself; this only guards
            # against a branch thread that outlived it.
            emotion_timeout_seconds=(
                self._emotion_total_timeout_seconds + EMOTION_TIMEOUT_GRACE_SECONDS
            ),
            scene_timeout_seconds=self._scene_timeout_seconds,
        )
        decide_scene = None
        if prepared_scene is not None:
            context, thresholds = prepared_scene

            def decide_scene() -> str | None:
                predict_fn = (
                    (
                        lambda history, current: self._scene_predict.predict(
                            history, current
                        )
                    )
                    if self._scene_predict is not None
                    else None
                )
                # Measured here, not before the use case runs: the branch budget
                # starts with this closure, so charging it for cleaning and
                # language detection would hand the fallback less than the API does.
                fallback_fn = self._scene_fallback(
                    config_id=memory_config_id,
                    tenant_id=tenant_id,
                    scene_started=time.monotonic(),
                )
                return resolve_decision(
                    context,
                    thresholds=thresholds,
                    predict=predict_fn,
                    fallback=fallback_fn,
                )

        try:
            result = use_case.execute(
                request,
                scene_decision=decide_scene if prepared_scene is not None else None,
            )
        except Exception as exc:
            state = getattr(exc, "dialogue_write_state", None)
            if (
                isinstance(state, Mapping)
                and state.get("content_written") is True
                and getattr(exc, "embedding_missing", False)
            ):
                # Neo4j committed an un-embedded Dialogue and only the
                # projection failed: still emit the alert before failing the unit.
                self._report_embedding_failure(
                    request=request,
                    tenant_id=tenant_id,
                    model_name=embedding_model_name,
                )
            raise
        # The Dialogue is now durable: report an Embedding degradation before the
        # scene step, so a later scene failure cannot swallow the alert. A late
        # fast write blocked by an existing normal node does not alert: it did
        # not write the content or vector.
        if (
            result.status == WRITE_STATUS
            and not result.embedded
            and result.content_written
        ):
            self._report_embedding_failure(
                request=request,
                tenant_id=tenant_id,
                model_name=embedding_model_name,
            )
        # API parity: a dropped message still records a scene boundary. The API's
        # fast pipeline returns ``direct_decision or CONTINUE`` for drops and the
        # task persists it; skipping it here would change the scene turn counts
        # used by later messages.
        dropped = result.status != WRITE_STATUS
        decision = result.scene_decision
        if dropped and prepared_scene is not None:
            direct = prepared_scene[0].direct_decision
            decision = direct if direct is not None else CONTINUE
        scene, summary_task_id = self._persist_scene(prepared_scene, request, decision)
        # The API returns ``scene_decision`` as-is; a None here already means
        # "no context/decision", so replacing unconditionally cannot lose one.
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
        except Exception as exc:  # noqa: BLE001 - never raises, caller decides
            # A missing tenant fails closed in ``execute``; the API also fails
            # the unit when it cannot load the config.
            logger.warning("fast write tenant lookup failed: %s", exc)
            return ""

    def _config_settings(self, config_id: str):
        """Read the config switches once; ``None`` means payload-only wiring.

        A read failure degrades to the payload/defaults for workspace, emotion
        and scene policy (the same degradation the API applies when the config
        row is unavailable at admission).
        """

        if self._config_reader is None:
            return None
        try:
            return self._config_reader.settings(config_id)
        except Exception as exc:  # noqa: BLE001 - fall back to the payload
            logger.warning("fast write config settings read failed: %s", exc)
            return None

    def _config_embedding(self, config_id: str) -> str:
        """The embedding model the config resolves to *now*, or ``""``.

        A read failure returns ``""`` so the caller falls back to the producer's
        embedding-model snapshot instead of failing the unit.
        """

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

    def _config_llm(self, config_id: str) -> str:
        """The chat model the config resolves to *now*, or ``""``.

        The id lives in the workspace model slots, not in
        ``MemoryConfigSettings`` (which carries only the emotion/scene switches and
        the workspace id), so this mirrors ``_config_embedding``. A read failure
        returns ``""`` and the fallback stays off instead of failing the unit.
        """

        if self._config_reader is None:
            return ""
        slots = getattr(self._config_reader, "workspace_models", None)
        if slots is None:
            return ""
        try:
            value = slots(config_id).llm
        except Exception as exc:  # noqa: BLE001 - the fallback is optional
            logger.warning("fast write llm slot read failed: %s", exc)
            return ""
        return str(value).strip() if value else ""

    def _report_embedding_failure(
        self,
        *,
        request: FastWriteRequest,
        tenant_id: str,
        model_name: str = "",
    ) -> None:
        """Best-effort extraction alert for a persisted Dialogue without a vector.

        Configuration errors fail the unit before the pipeline, so reaching here
        means the Embedding call itself failed (timeout, exception or empty
        result). The alert must never change the fast-write result.
        """

        reporter = self._extraction_alerts
        if reporter is None:
            return
        if not request.memory_message_id:
            logger.warning(
                "fast write embedding alert skipped: missing memory_message_id "
                "end_user=%s seq=%s",
                request.end_user_id,
                request.message_seq,
            )
            return
        try:
            reported = reporter.report(
                tenant_id=tenant_id,
                workspace_id=request.workspace_id,
                end_user_id=request.end_user_id,
                operation_id=request.memory_message_id,
                error_code="MODEL_CALL_FAILED",
                stage="model_call",
                impact="memory_vector_incomplete",
                model_type="embedding",
                model_name=model_name,
            )
            logger.info(
                "fast write embedding failure alert finished end_user=%s seq=%s "
                "operation_id=%s reported=%s",
                request.end_user_id,
                request.message_seq,
                request.memory_message_id,
                reported,
            )
        except Exception as exc:  # noqa: BLE001 - alerting must not fail the write
            logger.warning(
                "fast write embedding failure alert failed end_user=%s seq=%s error=%s",
                request.end_user_id,
                request.message_seq,
                type(exc).__name__,
            )

    def _validate_embedding_model(self, config_id: str, model_id: str) -> str:
        """API parity: reject a missing, cross-tenant or inactive model.

        Returns the validated model's display name for the Embedding alert so no
        extra lookup is needed on the failure path. The open-build reader
        implements the check; a reader without it (tests, optional extension
        wiring) skips validation rather than failing the unit for a missing
        method.
        """

        validate = getattr(self._config_reader, "validate_embedding_model", None)
        if validate is None:
            return ""
        name = validate(config_id, model_id)
        return name if isinstance(name, str) else ""

    def _emotion_fallback(self, config_id: str, tenant_id: str):
        """This unit's LLM fallback for the emotion branch, or ``None``.

        API parity: ``FastWritePipeline._classify_with_llm`` resolves the memory
        config's chat model and asks it for an ``EmotionDecision``. Everything is
        resolved inside the worker thread and only when GPUStack already failed,
        so a cache hit or a healthy GPUStack never reads the config or builds a
        client.
        """

        if self._chat_models is None:
            return None

        async def fallback(messages, schema):
            def call():
                llm_config_id = self._config_llm(config_id)
                if not llm_config_id or not tenant_id:
                    raise ValueError("emotion fallback has no chat model")
                model_id = ModelConfigId(uuid.UUID(str(llm_config_id)))
                tenant = TenantId(uuid.UUID(str(tenant_id)))
                # The shared wall clock is the cap; ``classify_emotion`` stops
                # waiting at its own deadline regardless of what this call does.
                model = self._chat_models.chat_model(
                    model_id,
                    tenant,
                    timeout_seconds=self._emotion_total_timeout_seconds,
                )
                return model.call_structured(messages, schema)

            # The chat client is blocking; keep it off the event loop that is
            # enforcing the shared deadline.
            return await asyncio.to_thread(call)

        return fallback

    def _scene_fallback(
        self,
        *,
        config_id: str,
        tenant_id: str,
        scene_started: float,
    ) -> Callable[[SceneContext], str] | None:
        """Build this unit's LLM fallback, or ``None`` when it is not wired.

        The fallback spends what is left of the API's 5 s scene budget
        (``SCENE_BOUNDARY_TIMEOUT_SECONDS``) and its own configured timeout,
        whichever ends first - a slow BERT therefore cannot hand the fallback
        more time than the branch was ever allowed.
        """

        if self._chat_models is None or self._prompts is None:
            return None
        llm_config_id = self._config_llm(config_id)
        if not llm_config_id or not tenant_id:
            return None
        try:
            model_id = ModelConfigId(uuid.UUID(str(llm_config_id)))
            tenant = TenantId(uuid.UUID(str(tenant_id)))
        except (TypeError, ValueError):
            logger.warning(
                "scene boundary fallback skipped: invalid llm model/tenant id "
                "config_id=%s",
                config_id,
            )
            return None
        scene_deadline = scene_started + self._scene_timeout_seconds

        def fallback(context: SceneContext) -> str:
            deadline = min(
                scene_deadline,
                time.monotonic() + self._scene_llm_timeout_seconds,
            )
            return predict_with_llm(
                context,
                llm_factory=lambda timeout: self._chat_models.chat_model(
                    model_id, tenant, timeout_seconds=timeout
                ),
                prompts=self._prompts,
                deadline=deadline,
                max_retries=self._scene_llm_max_retries,
                call_timeout_seconds=self._scene_llm_timeout_seconds,
            )

        return fallback

    def _scene_thresholds(self, config_id: str, payload: Mapping[str, Any], settings=None):
        """Config-derived thresholds, falling back to the payload in tests."""

        if settings is not None:
            return SceneThresholds(
                history_window_size=int(
                    getattr(settings, "scene_history_window_size", 4)
                ),
                idle_timeout_seconds=int(
                    getattr(settings, "scene_idle_timeout_seconds", 86400)
                ),
                max_turns=int(getattr(settings, "scene_max_turns", 10)),
                min_turns=int(getattr(settings, "scene_min_turns", 2)),
                continuity_threshold=float(
                    getattr(settings, "scene_threshold", 0.8)
                ),
            )
        raw_config = dict(payload.get("scene_config") or {})
        if not raw_config:
            return None
        return SceneThresholds(
            history_window_size=int(raw_config.get("history_window_size", 4)),
            idle_timeout_seconds=int(raw_config.get("idle_timeout_seconds", 86400)),
            max_turns=int(raw_config.get("max_turns", 10)),
            min_turns=int(raw_config.get("min_turns", 2)),
            continuity_threshold=float(raw_config.get("threshold", 0.8)),
        )

    def _prepare_scene(self, request, payload, settings=None):
        """Load the scene context before the write, like the API task.

        A load failure propagates: the API prepares the context outside its
        pipeline, so a broken scene query fails the unit before Neo4j is
        touched instead of masquerading as a successful write.
        """
        if self._scene_store is None:
            return None
        thresholds = self._scene_thresholds(request.config_id, payload, settings)
        if thresholds is None:
            return None
        message_id = request.memory_message_id
        if not message_id:
            return None
        raw = self._scene_store.load(
            end_user_id=request.end_user_id,
            message_id=message_id,
            history_window_size=thresholds.history_window_size,
        )
        if raw is None:
            return None
        return (
            build_context(
                raw,
                end_user_id=request.end_user_id,
                message_id=message_id,
                thresholds=thresholds,
            ),
            thresholds,
        )

    def _persist_scene(self, prepared, request, decision):
        """Persist the already-computed decision, then trigger the summary."""
        if prepared is None:
            return None, None
        context, _thresholds = prepared
        if not decision:
            # API parity: the task persists only a truthy decision, but the
            # pipeline result keeps whatever value it produced.
            return decision, None
        # API parity: save/claim failures fail the unit; they are not degraded. The
        # Dialogue is already durable here - the API task also persists the scene
        # decision only after `fast_write` returns.
        persisted = self._scene_store.save_boundary(
            end_user_id=request.end_user_id,
            message_id=request.memory_message_id,
            decision=decision,
        )
        task_id = self._dispatch_scene_summary(
            context, request, persisted, request.memory_message_id
        )
        return decision, task_id

    def _dispatch_scene_summary(self, context, request, persisted, message_id):
        """Same trigger as the API: claim the SHIFTED start, then enqueue summary."""
        previous = context.previous_shifted_message_id
        if persisted != "SHIFTED" or not previous or self._scene_summary_publisher is None:
            return None
        claimed = self._scene_store.claim_summary(
            end_user_id=request.end_user_id, scene_start_message_id=previous
        )
        if not claimed:
            return None
        try:
            return self._scene_summary_publisher.publish_scene_summary(
                payload={
                    "end_user_id": request.end_user_id,
                    "config_id": request.config_id,
                    "scene_start_message_id": previous,
                    "close_before_message_id": message_id,
                    "close_reason": "SHIFTED",
                },
                # Full scene auto-close is background work; the original API
                # dispatcher sent priority 0, which this level maps onto.
                priority=Priority.BACKGROUND,
            )
        except Exception:
            logger.exception(
                "scene summary dispatch failed, releasing claim: scene_start=%s "
                "close_before=%s",
                previous,
                message_id,
            )
            # A release failure must not mask the dispatch error: the claim can
            # still be recovered by the API scanner, but the original cause has
            # to reach the task log.
            try:
                self._scene_store.release_summary_claim(
                    end_user_id=request.end_user_id,
                    scene_start_message_id=previous,
                )
            except Exception:
                logger.exception(
                    "scene summary claim release failed: scene_start=%s",
                    previous,
                )
            raise


__all__ = ["NativeFastWriteExecutor"]
