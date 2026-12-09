"""Scene summary payload and the original P1V validation contract."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Confidence = Literal["HIGH", "MEDIUM", "LOW"]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GenerateSceneSummaryPayload(BaseModel):
    end_user_id: str
    config_id: str
    scene_start_message_id: str
    close_reason: Literal["SHIFTED", "IDLE_TIMEOUT"]
    close_before_message_id: str | None = None
    idle_high_watermark_message_id: str | None = None


class SceneMessage(BaseModel):
    id: str
    role: Literal["user", "assistant"]
    content: str
    created_at: datetime


_P1V_ELIGIBLE_REASONS = {
    "STABLE_RECALLABLE_MATTER",
    "ONGOING_RELATIONSHIP_ISSUE",
    "CONCRETE_EVENT_OR_DECISION",
    "REUSABLE_EXPERIENCE_OR_PLAN",
}

_P1V_NOT_ELIGIBLE_REASONS = {
    "PHATIC_ONLY",
    "EMOTIONAL_EXPRESSION_ONLY",
    "EPHEMERAL_SOCIAL_EXCHANGE",
    "LOW_INFORMATION_NO_MATTER",
    "MISSING_REFERENT",
    "SUMMARY_TOO_VAGUE",
    "UPSTREAM_CONTEXT_LOSS_SUSPECTED",
    "SCENE_FRAGMENT_INCOMPLETE",
}


class SceneValueSummaryOutput(_StrictModel):
    """Validated P1V result for SceneSummary generation and eligibility."""

    decision: Literal["ELIGIBLE", "NOT_ELIGIBLE"]
    topic_scope: str | None = Field(..., min_length=1, max_length=500)
    summary: str = Field(min_length=1, max_length=1200)
    reason_code: Literal[
        "STABLE_RECALLABLE_MATTER",
        "ONGOING_RELATIONSHIP_ISSUE",
        "CONCRETE_EVENT_OR_DECISION",
        "REUSABLE_EXPERIENCE_OR_PLAN",
        "PHATIC_ONLY",
        "EMOTIONAL_EXPRESSION_ONLY",
        "EPHEMERAL_SOCIAL_EXCHANGE",
        "LOW_INFORMATION_NO_MATTER",
        "MISSING_REFERENT",
        "SUMMARY_TOO_VAGUE",
        "UPSTREAM_CONTEXT_LOSS_SUSPECTED",
        "SCENE_FRAGMENT_INCOMPLETE",
    ]
    short_reason: str = Field(min_length=1, max_length=240)
    confidence: Confidence

    @model_validator(mode="after")
    def validate_decision_fields(self):
        if self.decision == "ELIGIBLE":
            if not self.topic_scope or self.reason_code not in _P1V_ELIGIBLE_REASONS:
                raise ValueError("ELIGIBLE requires topic_scope and an eligible reason")
        elif self.topic_scope is not None or self.reason_code not in _P1V_NOT_ELIGIBLE_REASONS:
            raise ValueError("NOT_ELIGIBLE requires null topic_scope and a matching reason")
        return self
