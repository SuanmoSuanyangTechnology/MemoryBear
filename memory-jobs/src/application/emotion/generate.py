"""Generate and save emotion suggestions through existing application ports."""

import json
import logging
from collections.abc import Callable

from src.application.emotion.dto import EmotionSuggestionsResult, GenerateEmotionSuggestionsCommand
from src.application.emotion.ports import EmotionSource
from src.application.emotion.schemas import EmotionSuggestions
from src.application.ports.shared.chat_model_factory import ChatModelFactory
from src.application.ports.shared.prompts import PromptCatalog
from src.application.ports.shared.uow import UnitOfWork
from src.application.ports.task_cache import TaskCache
from src.application.shared.generation import model_for_context, structured_data
from src.domain.emotion.analysis import EmotionAnalysis
from src.domain.shared.emotion_vocabulary import emotion_display_name

logger = logging.getLogger(__name__)


class GenerateEmotionSuggestionsUseCase:
    def __init__(
        self,
        uow: UnitOfWork,
        source: EmotionSource,
        models: ChatModelFactory,
        prompts: PromptCatalog,
        cache: TaskCache,
    ) -> None:
        self.uow, self.sources, self.models, self.prompts, self.cache = (
            uow,
            source,
            models,
            prompts,
            cache,
        )

    def execute(self, command: GenerateEmotionSuggestionsCommand) -> EmotionSuggestionsResult:
        with self.uow.read() as repos:
            context = repos.task_context.context(command.scope)
        if context["storage_type"] != "neo4j":
            raise ValueError("该任务仅支持 Neo4j 工作空间")
        key = (
            f"memory_jobs:operation:emotion_suggestions:{context['workspace_id']}:"
            f"{context['end_user_id']}"
        )
        with self.cache.lock(key):
            result = self.generate_and_save(context, command.language)
            self.cache.invalidate(context["end_user_id"], context["workspace_id"])
            return result

    def generate_and_save(
        self,
        context: dict,
        language: str,
        *,
        before_write: Callable[[], None] | None = None,
        background: bool = False,
    ) -> EmotionSuggestionsResult:
        user_id = context["end_user_id"]
        evidence = (
            self.sources.background_emotion_context(user_id)
            if background
            else self.sources.emotion_context(user_id)
        )
        analysis = EmotionAnalysis()
        health = analysis.health(evidence["emotions"], evidence["time_range"])
        if not evidence["emotions"]:
            health["emotion_distribution"] = evidence["all_counts"]
            if background and evidence["all_counts"]:
                health["total_emotion_count"] = sum(evidence["all_counts"].values())
        patterns = analysis.analyze_patterns(evidence["emotions"])
        distribution = health["emotion_distribution"]
        if background and language == "zh":
            distribution = {
                (emotion_display_name(code, "zh") or code): count
                for code, count in distribution.items()
            }
            dominant = patterns["dominant_negative_emotion"]
            patterns["dominant_negative_emotion"] = emotion_display_name(dominant, "zh") or dominant
        prompt = self.prompts.emotion_suggestions(
            health_data=health,
            patterns=patterns,
            user_profile=evidence["user_profile"],
            language=language,
            emotion_distribution_json=json.dumps(
                distribution, ensure_ascii=False, indent=2 if background else None
            ),
        )
        model = model_for_context(self.models, context)
        messages = [{"role": "user", "content": prompt}]
        try:
            model_options = {"prompt_only": True} if background else {}
            data = structured_data(
                model.call_structured(messages, EmotionSuggestions, **model_options),
                EmotionSuggestions,
            )
        except Exception:
            logger.warning(
                "emotion suggestion generation failed; using legacy fallback", exc_info=True
            )
            data = None
        if data is None or len(data["suggestions"]) < 3:
            data = EmotionSuggestions.model_validate(
                analysis.default_suggestions(health, language)
            ).model_dump(mode="json")
        data["suggestions"] = data["suggestions"][:5]
        if before_write is not None:
            before_write()
        with self.uow.transaction() as repos:
            repos.emotion_suggestions.save(context, data)
        return EmotionSuggestionsResult(data)
