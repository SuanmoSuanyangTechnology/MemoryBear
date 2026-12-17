"""Scene summary generation, replay and threshold dispatch over synchronous ports."""

import json
import logging
import time
from datetime import UTC, datetime

from src.application.ports.scene_summary import (
    SceneSummaryConfiguration,
    SceneSummaryDisplay,
    SceneSummaryMessages,
    SceneSummaryPrompts,
    SceneSummaryStorage,
)
from src.application.ports.shared.chat_model_factory import ChatModelFactory
from src.application.ports.shared.embedding_model_factory import EmbeddingModelFactory
from src.application.ports.shared.publishing import Priority, UnitPublisher
from src.application.scene_community.schemas import SceneSummaryNode
from src.application.scene_summary.dto import SceneSummaryResult
from src.application.scene_summary.schemas import (
    GenerateSceneSummaryPayload,
    SceneMessage,
    SceneValueSummaryOutput,
)
from src.domain.shared.ids import ModelConfigId, TenantId

logger = logging.getLogger(__name__)


class GenerateSceneSummaryUseCase:
    def __init__(
        self,
        *,
        configuration: SceneSummaryConfiguration,
        messages: SceneSummaryMessages,
        writer: SceneSummaryStorage,
        chat_models: ChatModelFactory,
        embeddings: EmbeddingModelFactory,
        prompts: SceneSummaryPrompts,
        display: SceneSummaryDisplay,
        publisher: UnitPublisher,
        max_message_chars: int,
    ):
        self._configuration = configuration
        self._messages = messages
        self.writer = writer
        self._chat_models = chat_models
        self._embeddings = embeddings
        self._prompts = prompts
        self._display = display
        self._publisher = publisher
        self._max_message_chars = max_message_chars

    def execute(self, payload: GenerateSceneSummaryPayload) -> SceneSummaryResult:
        started_at = time.monotonic()
        stage = "check_end_user"
        try:
            if self._configuration.is_active(payload.end_user_id):
                stage = "generate_summary"
                result = self._generate(payload)
            else:
                result = {"status": "skipped", "reason": "inactive_or_missing_end_user"}
            if result.get("community_dispatch_required"):
                stage = "dispatch_scene_community"
                result["scene_community_task_id"] = self._publisher.publish_scene_community(
                    end_user_id=payload.end_user_id, trigger="threshold", priority=Priority.NORMAL
                )
            logger.info(
                "[SceneSummary] generation completed: user=%s scene_start=%s "
                "close_reason=%s status=%s reason=%s summary_id=%s inactive=%s "
                "dispatched=%s elapsed_ms=%s",
                payload.end_user_id,
                payload.scene_start_message_id,
                payload.close_reason,
                result.get("status"),
                result.get("reason"),
                result.get("summary_id"),
                result.get("inactive_count"),
                bool(result.get("scene_community_task_id")),
                int((time.monotonic() - started_at) * 1000),
            )
            return SceneSummaryResult(result)
        except Exception as exc:
            logger.error(
                "[SceneSummary] generation failed: user=%s scene_start=%s "
                "stage=%s error_type=%s elapsed_ms=%s",
                payload.end_user_id,
                payload.scene_start_message_id,
                stage,
                type(exc).__name__,
                int((time.monotonic() - started_at) * 1000),
            )
            raise

    def _generate_content(self, messages, config):
        serialized = json.dumps(
            [
                {
                    "role": item.role,
                    "content": item.content,
                    "created_at": item.created_at.isoformat(),
                }
                for item in messages
            ],
            ensure_ascii=False,
        )
        prompt = self._prompts.summary(serialized)
        self._configuration.validate_models(
            config.llm_model_id, config.embedding_model_id, config.tenant_id
        )
        llm = self._chat_models.chat_model(
            ModelConfigId(config.llm_model_id), TenantId(config.tenant_id)
        )
        result = llm.call_structured(prompt, SceneValueSummaryOutput, strict=True)
        parsed = (
            result
            if isinstance(result, SceneValueSummaryOutput)
            else SceneValueSummaryOutput.model_validate(result)
        )
        embeddings = self._embeddings.embedding_model(
            ModelConfigId(config.embedding_model_id), TenantId(config.tenant_id)
        ).embed_documents([parsed.summary])
        if not embeddings or not embeddings[0]:
            raise RuntimeError("SceneSummary embedding is empty")
        return parsed, list(embeddings[0])

    def _generate(self, task: GenerateSceneSummaryPayload) -> dict:
        config = self._configuration.load(task.config_id)
        interval = self._messages.load_interval(
            end_user_id=task.end_user_id,
            scene_start_message_id=task.scene_start_message_id,
            close_before_message_id=task.close_before_message_id,
            idle_high_watermark_message_id=task.idle_high_watermark_message_id,
            idle_timeout_seconds=config.scene_idle_timeout_seconds,
            max_message_chars=self._max_message_chars,
            close_reason=task.close_reason,
        )
        if interval is None:
            return {"status": "skipped", "reason": "unstable_or_invalid_interval"}
        messages = [SceneMessage(**row) for row in interval["messages"]]
        total_chars = sum(len(message.content.strip()) for message in messages)
        if total_chars < config.scene_min_chars_to_summary:
            return {"status": "skipped", "reason": "below_min_chars"}

        source_ids = [message.id for message in messages]
        existing_ids = self.writer.get_scene_summary_source_ids(
            task.scene_start_message_id,
            task.end_user_id,
        )
        if existing_ids is not None:
            if existing_ids != source_ids:
                logger.warning(
                    "[SceneSummary] immutable summary source changed: "
                    "user=%s scene=%s existing_source_count=%s current_source_count=%s",
                    task.end_user_id,
                    task.scene_start_message_id,
                    len(existing_ids),
                    len(source_ids),
                )
            self.writer.republish_scene_summary(
                task.scene_start_message_id,
                task.end_user_id,
            )
            inactive_count = self.writer.count_inactive(task.end_user_id)
            return {
                "status": "skipped",
                "reason": "unchanged",
                "summary_id": task.scene_start_message_id,
                "inactive_count": inactive_count,
                "community_dispatch_required": (inactive_count >= int(config.batch_trigger_count)),
            }

        p1v, embedding = self._generate_content(messages, config)
        now = datetime.now(UTC)
        first, last = messages[0], messages[-1]
        summary = SceneSummaryNode(
            id=task.scene_start_message_id,
            end_user_id=task.end_user_id,
            conversation_id=interval["conversation_id"],
            content=p1v.summary,
            topic_scope=p1v.topic_scope,
            summary_embedding=embedding,
            source_message_ids=source_ids,
            start_message_id=task.scene_start_message_id,
            end_message_id=last.id,
            started_at=first.created_at.replace(tzinfo=UTC),
            ended_at=last.created_at.replace(tzinfo=UTC),
            turn_count=sum(1 for item in messages if item.role == "user"),
            close_reason=interval["close_reason"],
            config_id=task.config_id,
            community_eligibility=p1v.decision,
            community_status=("INACTIVE" if p1v.decision == "ELIGIBLE" else None),
            created_at=now,
            updated_at=now,
        )
        self.writer.create_scene_summary_if_absent(summary.model_dump(exclude_none=True))

        # 长期固化展示事件：摘要成功落库后 best effort 落 PG。
        # 使用内存中已有的 summary 组装，不回查 Neo4j；写入失败只记日志，
        # 不能把已成功的 SceneSummary 改判为失败，也不触发摘要重新生成。
        try:
            self._display.save(task.end_user_id, summary.model_dump())
        except Exception as e:
            logger.warning(
                f"[EngineDisplay] 长期固化展示写入异常（不影响主流程）: {e}",
                exc_info=True,
            )

        inactive_count = self.writer.count_inactive(task.end_user_id)
        logger.info(
            "[SceneSummary] P1V scene=%s decision=%s reason=%s confidence=%s",
            summary.id,
            p1v.decision,
            p1v.reason_code,
            p1v.confidence,
        )
        return {
            "status": "success",
            "summary_id": summary.id,
            "community_eligibility": p1v.decision,
            "inactive_count": inactive_count,
            "community_dispatch_required": (inactive_count >= int(config.batch_trigger_count)),
        }
