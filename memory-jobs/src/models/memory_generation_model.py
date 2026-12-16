"""Host-owned tables the generation tasks read to resolve the LLM.

These stay owned by the API migration chain; the generation tasks only read
them. The one write this service performs (the generated insight/summary text on
``end_users``) goes through ``EndUser`` in ``end_user_model``.
"""

from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String
from sqlalchemy.dialects.postgresql import JSONB, UUID

from src.models.base import Base


class MemoryConfigRow(Base):
    __tablename__ = "memory_config"

    config_id = Column(UUID(as_uuid=True), primary_key=True)
    workspace_id = Column(UUID(as_uuid=True), nullable=True)
    updated_at = Column(DateTime, nullable=True)
    config_id_old = Column(Integer, nullable=True)
    enable_llm_summary = Column(Boolean, nullable=True)
    forgetting_threshold = Column(Float, nullable=True)
    batch_trigger_count = Column(Integer, nullable=True)
    candidate_community_limit = Column(Integer, nullable=True)
    compare_all_same_category_communities = Column(Boolean, nullable=True)

    # Full legacy cache snapshots also carry the other engine settings.
    config_name = Column(String, nullable=True)
    enable_llm_dedup_blockwise = Column(Boolean, nullable=True)
    enable_llm_disambiguation = Column(Boolean, nullable=True)
    deep_retrieval = Column(Boolean, nullable=True)
    t_type_strict = Column(Float, nullable=True)
    t_name_strict = Column(Float, nullable=True)
    t_overall = Column(Float, nullable=True)
    chunker_strategy = Column(String, nullable=True)
    pruning_enabled = Column(Boolean, nullable=True)
    pruning_threshold = Column(Float, nullable=True)
    enable_self_reflexion = Column(Boolean, nullable=True)
    iteration_period = Column(String, nullable=True)
    reflexion_range = Column(String, nullable=True)
    baseline = Column(String, nullable=True)
    statement_granularity = Column(Integer, nullable=True)
    include_dialogue_context = Column(Boolean, nullable=True)
    max_context = Column(Integer, nullable=True)
    lambda_time = Column(Float, nullable=True)
    lambda_mem = Column(Float, nullable=True)
    offset = Column(Float, nullable=True)
    scene_threshold = Column(Float, nullable=True)
    scene_history_window_size = Column(Integer, nullable=True)
    scene_min_turns = Column(Integer, nullable=True)
    scene_max_turns = Column(Integer, nullable=True)
    scene_idle_timeout_seconds = Column(Integer, nullable=True)
    scene_min_chars_to_summary = Column(Integer, nullable=True)
    time_decay_penalty = Column(Float, nullable=True)
    rebuild_new_scene_community_count_enabled = Column(Boolean, nullable=True)
    rebuild_new_scene_community_count = Column(Integer, nullable=True)
    rebuild_interval_enabled = Column(Boolean, nullable=True)
    rebuild_interval_days = Column(Integer, nullable=True)
    emotion_enabled = Column(Boolean, nullable=True)
    prediction_candidate_limit = Column(Integer, nullable=True)
    prediction_participant_limit = Column(Integer, nullable=True)
    prediction_max_steps = Column(Integer, nullable=True)
    prediction_recall_limit = Column(Integer, nullable=True)
    prediction_min_valid_memory_count = Column(Integer, nullable=True)
    prediction_embedding_min_similarity = Column(Float, nullable=True)
    preference_engine_enabled = Column(Boolean, nullable=True)
    preference_custom_keywords = Column(JSONB, nullable=True)


class WorkspaceDefaultModelPreset(Base):
    __tablename__ = "workspace_default_model_presets"

    id = Column(UUID(as_uuid=True), primary_key=True)
    singleton_key = Column(String, nullable=False)
    llm_model_config_id = Column(UUID(as_uuid=True), nullable=True)
    embedding_model_config_id = Column(UUID(as_uuid=True), nullable=True)
    rerank_model_config_id = Column(UUID(as_uuid=True), nullable=True)
    vision_model_config_id = Column(UUID(as_uuid=True), nullable=True)
    audio_model_config_id = Column(UUID(as_uuid=True), nullable=True)
    video_model_config_id = Column(UUID(as_uuid=True), nullable=True)


class ModelConfig(Base):
    __tablename__ = "model_configs"

    id = Column(UUID(as_uuid=True), primary_key=True)
    tenant_id = Column(UUID(as_uuid=True), nullable=True)
    name = Column(String, nullable=True)
    type = Column(String, nullable=True)
    provider = Column(String, nullable=True)
    is_active = Column(Boolean, nullable=True)
    is_public = Column(Boolean, nullable=True)


class EndUserInfo(Base):
    __tablename__ = "end_user_info"

    id = Column(UUID(as_uuid=True), primary_key=True)
    end_user_id = Column(UUID(as_uuid=True), nullable=False)
    meta_data = Column(JSONB, nullable=True)
    meta_data_new = Column(JSONB, nullable=True)
    updated_at = Column(DateTime, nullable=True)
