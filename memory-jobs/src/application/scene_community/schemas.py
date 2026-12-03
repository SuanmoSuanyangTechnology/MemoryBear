"""Original scene nodes and O1/P2/P3 validation contracts."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Confidence = Literal["HIGH", "MEDIUM", "LOW"]

_P2_ASSIGN_REASONS = {
    "SAME_BOUNDED_INSTANCE",
    "SAME_INSTANCE_DETAIL",
    "RETURN_TO_EXISTING_INSTANCE",
}
_P2_CREATE_REASONS = {
    "NO_MATCHING_INSTANCE",
    "DIFFERENT_BOUNDED_INSTANCE",
    "MAIN_MATTER_CHANGED",
    "OUTSIDE_SCOPE",
    "WOULD_REDEFINE_CORE",
    "ONLY_SAME_BROAD_DOMAIN",
    "ONLY_SHARED_ENTITY",
    "CONFLICTS_WITH_EXCLUSION_RULE",
    "NO_UNIQUE_MATCH",
    "INSUFFICIENT_MATCH_EVIDENCE",
}


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SceneSummaryNode(BaseModel):
    """A stable, idempotent long-term summary of one Scene."""

    id: str
    end_user_id: str
    conversation_id: str | None = None
    content: str
    topic_scope: str | None = None
    summary_embedding: list[float]
    source_message_ids: list[str]
    start_message_id: str
    end_message_id: str
    started_at: datetime
    ended_at: datetime
    turn_count: int
    close_reason: str
    config_id: str | None = None
    community_eligibility: Literal["ELIGIBLE", "NOT_ELIGIBLE"]
    community_category_l1: str | None = None
    scene_community_id: str | None = None
    community_status: Literal["INACTIVE", "ACTIVE"] | None = None
    created_at: datetime
    updated_at: datetime


class SceneCommunityNode(BaseModel):
    """A bounded community of SceneSummary nodes for one end user."""

    id: str = Field(min_length=1)
    end_user_id: str = Field(min_length=1)
    category_l1: str = Field(min_length=1)
    topic_name: str | None = None
    topic_scope: str | None = None
    boundary_instance_anchor: str | None = None
    boundary_lifecycle_anchor: str | None = None
    boundary_primary_matter: str | None = None
    boundary_include_rule: str | None = None
    boundary_exclude_rule: str | None = None
    summary: str = Field(min_length=1)
    summary_embedding: list[float] = Field(min_length=1)
    member_count: int = Field(ge=1)
    started_at: datetime
    ended_at: datetime
    created_at: datetime
    updated_at: datetime


class SceneOntologyRouteOutput(_StrictModel):
    """Validated O1 result. Category membership is checked by the caller."""

    category_l1: str = Field(min_length=1)
    reason_code: Literal[
        "CLEAR_MAIN_CATEGORY",
        "MAIN_WITH_SECONDARY_CATEGORY",
        "ROUTED_TO_OTHER",
    ]
    short_reason: str = Field(min_length=1, max_length=240)
    confidence: Confidence

    @model_validator(mode="after")
    def validate_other_reason(self):
        routed_to_other = self.reason_code == "ROUTED_TO_OTHER"
        if (self.category_l1 == "other") != routed_to_other:
            raise ValueError("other must be paired with ROUTED_TO_OTHER")
        return self


class CommunityJudgeOutput(_StrictModel):
    """Validated P2 assignment decision."""

    decision: Literal["ASSIGN_EXISTING", "CREATE_NEW"]
    target_community_id: str | None = Field(...)
    reason_code: Literal[
        "SAME_BOUNDED_INSTANCE",
        "SAME_INSTANCE_DETAIL",
        "RETURN_TO_EXISTING_INSTANCE",
        "NO_MATCHING_INSTANCE",
        "DIFFERENT_BOUNDED_INSTANCE",
        "MAIN_MATTER_CHANGED",
        "OUTSIDE_SCOPE",
        "WOULD_REDEFINE_CORE",
        "ONLY_SAME_BROAD_DOMAIN",
        "ONLY_SHARED_ENTITY",
        "CONFLICTS_WITH_EXCLUSION_RULE",
        "NO_UNIQUE_MATCH",
        "INSUFFICIENT_MATCH_EVIDENCE",
    ]
    short_reason: str = Field(min_length=1, max_length=240)
    confidence: Confidence

    @model_validator(mode="after")
    def validate_decision_fields(self):
        if self.decision == "ASSIGN_EXISTING":
            if not self.target_community_id or self.reason_code not in _P2_ASSIGN_REASONS:
                raise ValueError("ASSIGN_EXISTING requires a target and matching reason")
        elif self.target_community_id is not None or self.reason_code not in _P2_CREATE_REASONS:
            raise ValueError("CREATE_NEW requires a null target and matching reason")
        return self


class CommunityBoundarySummaryOutput(_StrictModel):
    """Validated P3 result; operation-mode invariants are checked by the service."""

    topic_name: str | None = Field(..., min_length=1, max_length=80)
    topic_scope: str | None = Field(..., min_length=1, max_length=500)
    boundary_instance_anchor: str | None = Field(..., min_length=1, max_length=240)
    boundary_lifecycle_anchor: str | None = Field(..., min_length=1, max_length=240)
    boundary_primary_matter: str | None = Field(..., min_length=1, max_length=240)
    boundary_include_rule: str | None = Field(..., min_length=1, max_length=500)
    boundary_exclude_rule: str | None = Field(..., min_length=1, max_length=500)
    summary: str = Field(min_length=1, max_length=1200)
    short_reason: str = Field(min_length=1, max_length=240)
    confidence: Confidence
