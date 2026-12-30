"""Synchronous structured calls for the four implicit-profile analyzers."""

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, Field

from src.application.implicit_emotions.schemas import UserMemorySummary
from src.application.ports.shared.chat_model import ChatModel
from src.domain.shared.clock import to_iso_z


class PreferenceAnalysisResponse(BaseModel):
    """Response model for preference analysis."""

    preferences: list[dict[str, Any]] = Field(default_factory=list)


class DimensionAnalysisResponse(BaseModel):
    """Response model for dimension analysis."""

    dimensions: dict[str, dict[str, Any]] = Field(default_factory=dict)


class InterestAnalysisResponse(BaseModel):
    """Response model for interest analysis."""

    interest_distribution: dict[str, dict[str, Any]] = Field(default_factory=dict)


class HabitAnalysisResponse(BaseModel):
    """Response model for habit analysis."""

    habits: list[dict[str, Any]] = Field(default_factory=list)


class ImplicitAnalysisError(RuntimeError):
    """A model call or its structured response failed."""


class ImplicitMemoryLLMClient:
    def __init__(
        self,
        model: ChatModel,
        render: Callable[[str, list[dict[str, Any]], str], str],
        heartbeat: Callable[[], None],
    ) -> None:
        self._model = model
        self._render = render
        self._heartbeat = heartbeat

    def analyze_preferences(
        self, user_summaries: list[UserMemorySummary], user_id: str
    ) -> dict[str, Any]:
        return self._analyze("preference", PreferenceAnalysisResponse, user_summaries, user_id)

    def analyze_dimensions(
        self, user_summaries: list[UserMemorySummary], user_id: str
    ) -> dict[str, Any]:
        return self._analyze("dimension", DimensionAnalysisResponse, user_summaries, user_id)

    def analyze_interests(
        self, user_summaries: list[UserMemorySummary], user_id: str
    ) -> dict[str, Any]:
        return self._analyze("interest", InterestAnalysisResponse, user_summaries, user_id)

    def analyze_habits(
        self, user_summaries: list[UserMemorySummary], user_id: str
    ) -> dict[str, Any]:
        return self._analyze("habit", HabitAnalysisResponse, user_summaries, user_id)

    def _analyze(
        self, kind: str, schema: type[BaseModel], summaries: list[UserMemorySummary], user_id: str
    ) -> dict[str, Any]:
        self._heartbeat()
        inputs = [
            {
                "summary_id": summary.summary_id,
                "user_content": summary.user_content,
                "timestamp": to_iso_z(summary.timestamp),
                "summary_type": summary.summary_type,
                "confidence_score": summary.confidence_score,
            }
            for summary in summaries
        ]
        prompt = self._render(kind, inputs, user_id)
        try:
            result = self._model.call_structured([{"role": "user", "content": prompt}], schema)
            return schema.model_validate(result).model_dump()
        except Exception as exc:
            raise ImplicitAnalysisError(f"Implicit {kind} model call failed") from exc
