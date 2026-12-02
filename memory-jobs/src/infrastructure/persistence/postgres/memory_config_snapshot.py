"""Full JSON snapshot compatible with the API's synchronous memory_config cache.

The fields, validation and builder mirror api/app/schemas/memory_config_schema.py
and MemoryConfigService._build_memory_config. Differential tests protect both
directions of cache sharing without importing the API into this worker.
"""

from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

SceneThreshold = Annotated[float, Field(ge=0.5, le=0.95)]

SceneHistoryWindowSize = Annotated[int, Field(ge=1, le=4)]

SceneMinTurns = Annotated[int, Field(ge=0, le=10)]

SceneMaxTurns = Annotated[int, Field(ge=5, le=100)]

SceneIdleTimeoutSeconds = Annotated[int, Field(ge=60, le=30 * 24 * 60 * 60)]

SceneMinCharsToSummary = Annotated[int, Field(ge=0, le=200)]

SceneTimeDecayPenalty = Annotated[float, Field(ge=0, le=0.2)]


def validate_scene_turn_range(scene_min_turns: int, scene_max_turns: int) -> None:
    if scene_min_turns >= scene_max_turns:
        raise ValueError("scene_min_turns must be less than scene_max_turns")


BatchTriggerCount = Annotated[int, Field(ge=1, le=50)]

CandidateCommunityLimit = Annotated[int, Field(ge=1, le=8)]


class MemoryConfigSnapshot(BaseModel):
    """Complete configuration value stored under the existing API cache key."""

    model_config = ConfigDict(frozen=True)

    config_id: UUID
    config_name: str
    workspace_id: UUID
    workspace_name: str
    tenant_id: UUID

    embedding_model_id: UUID
    embedding_model_name: str
    llm_model_id: UUID
    llm_model_name: str

    storage_type: str

    chunker_strategy: str = "RecursiveChunker"
    reflexion_enabled: bool = False
    reflexion_iteration_period: int = 3
    reflexion_range: str = "partial"
    reflexion_baseline: str = "TIME"

    loaded_at: datetime

    rerank_model_id: UUID | None = None
    rerank_model_name: str | None = None
    video_model_id: UUID | None = None
    video_model_name: str | None = None
    vision_model_id: UUID | None = None
    vision_model_name: str | None = None
    audio_model_id: UUID | None = None
    audio_model_name: str | None = None

    llm_params: dict[str, Any] = Field(default_factory=dict)
    embedding_params: dict[str, Any] = Field(default_factory=dict)
    config_version: str = "2.0"

    # Pipeline config: Deduplication
    enable_llm_dedup_blockwise: bool = False
    enable_llm_disambiguation: bool = False
    deep_retrieval: bool = True
    t_type_strict: float = 0.8
    t_name_strict: float = 0.8
    t_overall: float = 0.8

    # Pipeline config: Statement extraction
    statement_granularity: int = 2
    include_dialogue_context: bool = False
    max_dialogue_context_chars: int = 1000

    # Pipeline config: Forgetting engine
    lambda_time: float = 0.5
    lambda_mem: float = 0.5
    offset: float = 0.0

    # Pipeline config: Pruning
    pruning_enabled: bool = True
    pruning_threshold: float = 0.5

    # Pipeline config: Scene boundary and SceneSummary
    scene_threshold: SceneThreshold = 0.8
    scene_history_window_size: SceneHistoryWindowSize = 4
    scene_min_turns: SceneMinTurns = 2
    scene_max_turns: SceneMaxTurns = 10
    scene_idle_timeout_seconds: SceneIdleTimeoutSeconds = 86400
    scene_min_chars_to_summary: SceneMinCharsToSummary = 0
    time_decay_penalty: SceneTimeDecayPenalty = 0.1

    # Pipeline config: SceneCommunity (rebuild settings are storage-only in v0.4.8)
    batch_trigger_count: BatchTriggerCount = 20
    candidate_community_limit: CandidateCommunityLimit = 3
    compare_all_same_category_communities: bool = False
    rebuild_new_scene_community_count_enabled: bool = True
    rebuild_new_scene_community_count: int = 50
    rebuild_interval_enabled: bool = True
    rebuild_interval_days: int = 1

    # Pipeline config: Emotion extraction
    emotion_enabled: bool = False

    # Prediction engine
    prediction_candidate_limit: int = 8
    prediction_participant_limit: int = 3
    prediction_max_steps: int = 4
    prediction_recall_limit: int = 20
    prediction_min_valid_memory_count: int = 3
    prediction_embedding_min_similarity: float = 0.7
    # Pipeline config: Coding Agent preference extension
    preference_engine_enabled: bool = False
    preference_custom_keywords: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_required_fields(self):
        """Validate configuration after construction."""
        if not self.config_name or not self.config_name.strip():
            raise ValueError("Configuration name cannot be empty")

        if not self.embedding_model_id:
            raise ValueError("Embedding model ID is required")

        if not self.llm_model_id:
            raise ValueError("LLM model ID is required")
        validate_scene_turn_range(self.scene_min_turns, self.scene_max_turns)
        return self


def build_memory_config_snapshot(
    memory_config_row,
    workspace,
    llm_uuid,
    llm_name,
    embedding_uuid,
    embedding_name,
    rerank_uuid,
    rerank_name,
    vision_uuid,
    vision_name,
    audio_uuid,
    audio_name,
    video_uuid,
    video_name,
) -> MemoryConfigSnapshot:
    """Build the same complete cache value as the API's configuration loader."""
    return MemoryConfigSnapshot(
        config_id=memory_config_row.config_id,
        config_name=memory_config_row.config_name,
        workspace_id=workspace.id,
        workspace_name=workspace.name,
        tenant_id=workspace.tenant_id,
        llm_model_id=llm_uuid,
        llm_model_name=llm_name,
        embedding_model_id=embedding_uuid,
        embedding_model_name=embedding_name,
        rerank_model_id=rerank_uuid,
        rerank_model_name=rerank_name,
        video_model_id=video_uuid,
        video_model_name=video_name,
        vision_model_id=vision_uuid,
        vision_model_name=vision_name,
        audio_model_id=audio_uuid,
        audio_model_name=audio_name,
        storage_type=workspace.storage_type or "neo4j",
        chunker_strategy=memory_config_row.chunker_strategy or "RecursiveChunker",
        reflexion_enabled=memory_config_row.enable_self_reflexion or False,
        reflexion_iteration_period=int(memory_config_row.iteration_period or "3"),
        reflexion_range=memory_config_row.reflexion_range or "partial",
        reflexion_baseline=memory_config_row.baseline or "Time",
        loaded_at=datetime.now(UTC).replace(tzinfo=None),
        # Pipeline config: Deduplication
        enable_llm_dedup_blockwise=bool(memory_config_row.enable_llm_dedup_blockwise)
        if memory_config_row.enable_llm_dedup_blockwise is not None
        else False,
        enable_llm_disambiguation=bool(memory_config_row.enable_llm_disambiguation)
        if memory_config_row.enable_llm_disambiguation is not None
        else False,
        deep_retrieval=bool(memory_config_row.deep_retrieval)
        if memory_config_row.deep_retrieval is not None
        else True,
        t_type_strict=float(memory_config_row.t_type_strict)
        if memory_config_row.t_type_strict is not None
        else 0.8,
        t_name_strict=float(memory_config_row.t_name_strict)
        if memory_config_row.t_name_strict is not None
        else 0.8,
        t_overall=float(memory_config_row.t_overall)
        if memory_config_row.t_overall is not None
        else 0.8,
        # Pipeline config: Statement extraction
        statement_granularity=int(memory_config_row.statement_granularity)
        if memory_config_row.statement_granularity is not None
        else 2,
        include_dialogue_context=bool(memory_config_row.include_dialogue_context)
        if memory_config_row.include_dialogue_context is not None
        else False,
        max_dialogue_context_chars=int(memory_config_row.max_context)
        if memory_config_row.max_context is not None
        else 1000,
        # Pipeline config: Forgetting engine
        lambda_time=float(memory_config_row.lambda_time)
        if memory_config_row.lambda_time is not None
        else 0.5,
        lambda_mem=float(memory_config_row.lambda_mem)
        if memory_config_row.lambda_mem is not None
        else 0.5,
        offset=float(memory_config_row.offset) if memory_config_row.offset is not None else 0.0,
        # Pipeline config: Pruning
        pruning_enabled=bool(memory_config_row.pruning_enabled)
        if memory_config_row.pruning_enabled is not None
        else False,
        pruning_threshold=float(memory_config_row.pruning_threshold)
        if memory_config_row.pruning_threshold is not None
        else 0.5,
        # Pipeline config: Scene boundary and SceneSummary
        scene_threshold=float(
            memory_config_row.scene_threshold
            if memory_config_row.scene_threshold is not None
            else 0.8
        ),
        scene_history_window_size=int(
            memory_config_row.scene_history_window_size
            if memory_config_row.scene_history_window_size is not None
            else 4
        ),
        scene_min_turns=int(
            memory_config_row.scene_min_turns
            if memory_config_row.scene_min_turns is not None
            else 2
        ),
        scene_max_turns=int(
            memory_config_row.scene_max_turns
            if memory_config_row.scene_max_turns is not None
            else 10
        ),
        scene_idle_timeout_seconds=int(
            memory_config_row.scene_idle_timeout_seconds
            if memory_config_row.scene_idle_timeout_seconds is not None
            else 86400
        ),
        scene_min_chars_to_summary=int(
            memory_config_row.scene_min_chars_to_summary
            if memory_config_row.scene_min_chars_to_summary is not None
            else 0
        ),
        time_decay_penalty=float(
            memory_config_row.time_decay_penalty
            if memory_config_row.time_decay_penalty is not None
            else 0.1
        ),
        # Pipeline config: SceneCommunity
        batch_trigger_count=int(
            memory_config_row.batch_trigger_count
            if memory_config_row.batch_trigger_count is not None
            else 20
        ),
        candidate_community_limit=int(
            memory_config_row.candidate_community_limit
            if memory_config_row.candidate_community_limit is not None
            else 3
        ),
        compare_all_same_category_communities=bool(
            memory_config_row.compare_all_same_category_communities
        ),
        rebuild_new_scene_community_count_enabled=(
            bool(memory_config_row.rebuild_new_scene_community_count_enabled)
            if memory_config_row.rebuild_new_scene_community_count_enabled is not None
            else True
        ),
        rebuild_new_scene_community_count=int(
            memory_config_row.rebuild_new_scene_community_count
            if memory_config_row.rebuild_new_scene_community_count is not None
            else 50
        ),
        rebuild_interval_enabled=(
            bool(memory_config_row.rebuild_interval_enabled)
            if memory_config_row.rebuild_interval_enabled is not None
            else True
        ),
        rebuild_interval_days=int(
            memory_config_row.rebuild_interval_days
            if memory_config_row.rebuild_interval_days is not None
            else 1
        ),
        # Pipeline config: Emotion extraction
        emotion_enabled=bool(memory_config_row.emotion_enabled)
        if memory_config_row.emotion_enabled is not None
        else False,
        # Prediction engine
        prediction_candidate_limit=int(memory_config_row.prediction_candidate_limit),
        prediction_participant_limit=int(memory_config_row.prediction_participant_limit),
        prediction_max_steps=int(memory_config_row.prediction_max_steps),
        prediction_recall_limit=int(memory_config_row.prediction_recall_limit),
        prediction_min_valid_memory_count=int(memory_config_row.prediction_min_valid_memory_count),
        prediction_embedding_min_similarity=float(
            memory_config_row.prediction_embedding_min_similarity
        ),
        # Pipeline config: Coding Agent preference extension
        preference_engine_enabled=bool(
            getattr(memory_config_row, "preference_engine_enabled", False)
        ),
        preference_custom_keywords=tuple(
            getattr(memory_config_row, "preference_custom_keywords", None) or []
        ),
    )
