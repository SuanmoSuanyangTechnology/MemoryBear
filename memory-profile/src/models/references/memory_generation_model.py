"""Read-only mappings used to resolve LLM configuration for generation.

These tables stay owned by the API migration chain; the generation path only
reads them. The one write this service performs (the generated insight/summary
text on ``end_users``) goes through ``EndUser`` in ``end_user_model``.
"""

from sqlalchemy import ARRAY, Boolean, Column, DateTime, String, text
from sqlalchemy.dialects.postgresql import JSON, JSONB, UUID

from src.models.base import ReadOnlyBase


class WorkspaceDefaultModelPreset(ReadOnlyBase):
    __tablename__ = "workspace_default_model_presets"

    id = Column(UUID(as_uuid=True), primary_key=True)
    singleton_key = Column(String, nullable=False)
    llm_model_config_id = Column(UUID(as_uuid=True), nullable=False)
    embedding_model_config_id = Column(UUID(as_uuid=True), nullable=False)
    rerank_model_config_id = Column(UUID(as_uuid=True), nullable=False)
    vision_model_config_id = Column(UUID(as_uuid=True), nullable=False)
    audio_model_config_id = Column(UUID(as_uuid=True), nullable=False)
    video_model_config_id = Column(UUID(as_uuid=True), nullable=False)


class ModelConfig(ReadOnlyBase):
    __tablename__ = "model_configs"

    id = Column(UUID(as_uuid=True), primary_key=True)
    tenant_id = Column(UUID(as_uuid=True), nullable=False)
    name = Column(String, nullable=False)
    type = Column(String, nullable=False)
    provider = Column(String, nullable=False, comment="供应商", server_default="composite")
    input_modalities = Column(ARRAY(String), default=list, nullable=False, server_default=text("'{}'::varchar[]"),
                              comment="输入模态（如['text','image','audio','video']）")
    output_modalities = Column(ARRAY(String), default=list, nullable=False, server_default=text("'{}'::varchar[]"),
                               comment="输出模态（如['text','image','audio']）")
    features = Column(ARRAY(String), default=list, nullable=False, server_default=text("'{}'::varchar[]"),
                      comment="能力特征（如['thinking','json_output','function_call']）")
    is_active = Column(Boolean, nullable=False)
    is_public = Column(Boolean, nullable=False)
    model_id = Column(UUID(as_uuid=True), nullable=True)
    custom_channel_id = Column("channel_id", UUID(as_uuid=True), nullable=True)
    config = Column(JSON, nullable=True)
    capability = Column(ARRAY(String), nullable=True)
    is_omni = Column(Boolean, nullable=True)


class ModelBase(ReadOnlyBase):
    """API-owned base model identity and runtime deprecation flag."""

    __tablename__ = "model_bases"

    id = Column(UUID(as_uuid=True), primary_key=True)
    is_deprecated = Column(Boolean, nullable=False)


class EndUserInfo(ReadOnlyBase):
    __tablename__ = "end_user_info"

    id = Column(UUID(as_uuid=True), primary_key=True)
    end_user_id = Column(UUID(as_uuid=True), nullable=False)
    #: Display columns mirrored from the API-owned end_user_info table.
    other_name = Column(String, nullable=False)
    aliases = Column(ARRAY(String), nullable=True)
    meta_data = Column(JSONB, nullable=True)
    meta_data_new = Column(JSONB, nullable=True)
    created_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=True)
