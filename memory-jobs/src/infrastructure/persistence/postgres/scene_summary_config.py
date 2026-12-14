"""Read the payload configuration from PG on every attempt, retaining API validation."""

from __future__ import annotations

import logging
import time
import uuid
from uuid import UUID

from pydantic import model_validator
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from src.application.ports.scene_summary import SceneSummaryConfig, SceneSummaryConfiguration
from src.domain.shared.clock import utc_now_naive as utcnow_naive
from src.infrastructure.persistence.postgres.memory_config_snapshot import (
    MemoryConfigSnapshot,
    validate_scene_turn_range,
)
from src.infrastructure.postgres import PostgresManager
from src.infrastructure.scene_summary_errors import (
    ConfigurationError,
    InvalidConfigError,
    ModelInactiveError,
    ModelNotFoundError,
)
from src.models import EndUser, MemoryConfigRow, ModelConfig, Workspace, WorkspaceDefaultModelPreset

logger = logging.getLogger(__name__)


class MemoryConfig(MemoryConfigSnapshot):
    """Keep the API's required-field exception vocabulary over the shared values."""

    @model_validator(mode="after")
    def _validate_required_fields(self):
        if not self.config_name or not self.config_name.strip():
            raise InvalidConfigError("Configuration name cannot be empty")
        if not self.embedding_model_id:
            raise InvalidConfigError("Embedding model ID is required")
        if not self.llm_model_id:
            raise InvalidConfigError("LLM model ID is required")
        validate_scene_turn_range(self.scene_min_turns, self.scene_max_turns)
        return self


class ModelConfigRepository:
    @staticmethod
    def get_by_id(db, model_id, tenant_id=None):
        query = select(ModelConfig).where(ModelConfig.id == model_id)
        if tenant_id:
            query = query.where(or_(ModelConfig.tenant_id == tenant_id, ModelConfig.is_public))
        return db.scalar(query)


def _parse_model_id(
    model_id: str | UUID | None,
    model_type: str,
    config_id: UUID | None = None,
    workspace_id: UUID | None = None,
) -> UUID | None:
    if model_id is None:
        return None
    if isinstance(model_id, UUID):
        return model_id
    if isinstance(model_id, str):
        if not model_id.strip():
            return None
        try:
            return UUID(model_id.strip())
        except ValueError:
            raise InvalidConfigError(  # noqa: B904 - preserve the API exception context
                f"Invalid UUID format for {model_type} model ID: '{model_id}'",
                field_name=f"{model_type}_model_id",
                invalid_value=model_id,
                config_id=config_id,
                workspace_id=workspace_id,
            )
    raise InvalidConfigError(
        f"Invalid type for {model_type} model ID: expected str or UUID, "
        f"got {type(model_id).__name__}",
        field_name=f"{model_type}_model_id",
        invalid_value=model_id,
        config_id=config_id,
        workspace_id=workspace_id,
    )


def validate_model_exists_and_active(
    model_id: UUID,
    model_type: str,
    db: Session,
    tenant_id: UUID | None = None,
    config_id: UUID | None = None,
    workspace_id: UUID | None = None,
) -> tuple[str, bool]:

    start_time = time.time()

    try:
        # OPTIMIZED: Single query with tenant filter
        # We'll check tenant mismatch in the error handling
        model = ModelConfigRepository.get_by_id(db, model_id, tenant_id)
        elapsed_ms = (time.time() - start_time) * 1000

        if not model:
            # Model not found with tenant filter - check if it exists without filter
            model_without_tenant = ModelConfigRepository.get_by_id(db, model_id, tenant_id=None)

            if model_without_tenant:
                # Model exists but belongs to different tenant
                logger.warning(
                    "Model belongs to different tenant",
                    extra={
                        "model_id": str(model_id),
                        "model_type": model_type,
                        "model_name": model_without_tenant.name,
                        "model_tenant_id": str(model_without_tenant.tenant_id),
                        "requested_tenant_id": str(tenant_id),
                        "is_public": model_without_tenant.is_public,
                        "elapsed_ms": elapsed_ms,
                    },
                )
                raise ModelNotFoundError(
                    model_id=model_id,
                    model_type=model_type,
                    config_id=config_id,
                    workspace_id=workspace_id,
                    message=f"{model_type.title()} model {model_id} ({model_without_tenant.name}) "
                    "belongs to a different tenant "
                    f"(model tenant: {model_without_tenant.tenant_id}, "
                    f"workspace tenant: {tenant_id}). "
                    "The model is not public and cannot be accessed from this workspace.",
                )
            else:
                # Model doesn't exist at all
                logger.warning(
                    "Model not found",
                    extra={
                        "model_id": str(model_id),
                        "model_type": model_type,
                        "elapsed_ms": elapsed_ms,
                    },
                )
                raise ModelNotFoundError(
                    model_id=model_id,
                    model_type=model_type,
                    config_id=config_id,
                    workspace_id=workspace_id,
                    message=f"{model_type.title()} model {model_id} not found",
                )

        if not model.is_active:
            logger.warning(
                "Model inactive",
                extra={
                    "model_id": str(model_id),
                    "model_name": model.name,
                    "elapsed_ms": elapsed_ms,
                },
            )
            raise ModelInactiveError(
                model_id=model_id,
                model_name=model.name,
                model_type=model_type,
                config_id=config_id,
                workspace_id=workspace_id,
                message=f"{model_type.title()} model {model_id} ({model.name}) is inactive",
            )

        logger.debug(
            "Model validation successful",
            extra={"model_id": str(model_id), "model_name": model.name, "elapsed_ms": elapsed_ms},
        )
        return model.name, model.is_active

    except (ModelNotFoundError, ModelInactiveError):
        raise
    except Exception as e:
        logger.error(f"Model validation failed: {e}", exc_info=True)
        raise


def validate_and_resolve_model_id(
    model_id_str: str | UUID | None,
    model_type: str,
    db: Session,
    tenant_id: UUID | None = None,
    required: bool = False,
    config_id: UUID | None = None,
    workspace_id: UUID | None = None,
) -> tuple[UUID | None, str | None]:
    if model_id_str is None or (isinstance(model_id_str, str) and not model_id_str.strip()):
        if required:
            raise InvalidConfigError(
                f"{model_type.title()} model ID is required",
                field_name=f"{model_type}_model_id",
                invalid_value=model_id_str,
                config_id=config_id,
                workspace_id=workspace_id,
            )
        return None, None

    model_uuid = _parse_model_id(model_id_str, model_type, config_id, workspace_id)
    if model_uuid is None:
        if required:
            raise InvalidConfigError(
                f"{model_type.title()} model ID is required",
                field_name=f"{model_type}_model_id",
                invalid_value=model_id_str,
                config_id=config_id,
                workspace_id=workspace_id,
            )
        return None, None

    model_name, _ = validate_model_exists_and_active(
        model_uuid, model_type, db, tenant_id, config_id, workspace_id
    )
    return model_uuid, model_name


def _validate_config_id(config_id, db: Session):
    if isinstance(config_id, uuid.UUID):
        return config_id

    if config_id is None:
        raise InvalidConfigError(
            "Configuration ID cannot be None",
            field_name="config_id",
            invalid_value=config_id,
        )

    if isinstance(config_id, int):
        if config_id <= 0:
            raise InvalidConfigError(
                f"Configuration ID must be positive: {config_id}",
                field_name="config_id",
                invalid_value=config_id,
            )
        # 如果提供了数据库会话，尝试通过 config_id_old 查询 config_id
        if db is not None:
            # 查询 config_id_old 匹配的记录
            stmt = select(MemoryConfigRow).where(MemoryConfigRow.config_id_old == config_id)
            result = db.execute(stmt).scalars().first()
            if result:
                logger.info(f"Found config_id {result.config_id} for config_id_old {config_id}")
                return result.config_id

        raise InvalidConfigError(
            f"未找到 config_id_old={config_id} 对应的配置",
            field_name="config_id",
            invalid_value=config_id,
        )

    if isinstance(config_id, str):
        config_id_stripped = config_id.strip()

        # Try parsing as UUID first
        try:
            return uuid.UUID(config_id_stripped)
        except ValueError:
            pass

        # Fall back to integer parsing
        try:
            parsed_id = int(config_id_stripped)
            if parsed_id <= 0:
                raise InvalidConfigError(
                    f"Configuration ID must be positive: {parsed_id}",
                    field_name="config_id",
                    invalid_value=config_id,
                )

            # 如果提供了数据库会话，尝试通过 user_id 查询 config_id
            if db is not None:
                # 查询 config_id_old 匹配的记录
                stmt = select(MemoryConfigRow).where(MemoryConfigRow.config_id_old == parsed_id)
                result = db.execute(stmt).scalars().first()

                if result:
                    logger.info(f"Found config_id {result.config_id} for config_id_old {parsed_id}")
                    return result.config_id

            raise InvalidConfigError(
                f"未找到 config_id_old={parsed_id} 对应的配置",
                field_name="config_id",
                invalid_value=config_id,
            )
        except ValueError:
            raise InvalidConfigError(  # noqa: B904 - preserve the API exception context
                f"Invalid configuration ID format: '{config_id}' "
                "(must be UUID or positive integer)",
                field_name="config_id",
                invalid_value=config_id,
            )

    raise InvalidConfigError(
        "Invalid type for configuration ID: expected UUID, int or str, "
        f"got {type(config_id).__name__}",
        field_name="config_id",
        invalid_value=config_id,
    )


def _effective_workspace_models(workspace, preset) -> dict:
    if workspace.is_default_config and preset is not None:
        return {
            "llm": preset.llm_model_config_id,
            "embedding": preset.embedding_model_config_id,
            "rerank": preset.rerank_model_config_id,
            "vision": preset.vision_model_config_id,
            "audio": preset.audio_model_config_id,
            "video": preset.video_model_config_id,
        }
    return {
        "llm": workspace.llm,
        "embedding": workspace.embedding,
        "rerank": workspace.rerank,
        "vision": workspace.vision,
        "audio": workspace.audio,
        "video": workspace.video,
    }


def _build_memory_config(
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
) -> MemoryConfig:
    return MemoryConfig(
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
        loaded_at=utcnow_naive(),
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


class PostgresSceneSummaryConfiguration(SceneSummaryConfiguration):
    def __init__(self, postgres: PostgresManager):
        self._postgres = postgres

    def is_active(self, end_user_id: str) -> bool:
        with self._postgres.session() as session:
            return (
                session.scalar(
                    select(EndUser.id).where(
                        EndUser.id == UUID(end_user_id), EndUser.is_active.is_(True)
                    )
                )
                is not None
            )

    def load(self, config_id: str) -> SceneSummaryConfig:
        try:
            with self._postgres.session() as session:
                parsed = _validate_config_id(config_id, session)
                config = session.get(MemoryConfigRow, parsed)
                if config is None:
                    raise ConfigurationError(f"Configuration not found: config_id={config_id}")
                workspace = session.get(Workspace, config.workspace_id)
                if workspace is None:
                    if config.workspace_id is None:
                        raise ValueError(f"Configuration {parsed} has no associated workspace")
                    raise ValueError(
                        f"Workspace {config.workspace_id} not found for configuration {parsed}"
                    )
                preset = (
                    session.scalar(
                        select(WorkspaceDefaultModelPreset).where(
                            WorkspaceDefaultModelPreset.singleton_key == "default"
                        )
                    )
                    if workspace.is_default_config
                    else None
                )
                effective = _effective_workspace_models(workspace, preset)
                model_args = {}
                for slot, kind, required in (
                    ("embedding", "embedding", True),
                    ("llm", "llm", True),
                    ("rerank", "rerank", False),
                    ("vision", "llm", False),
                    ("audio", "llm", False),
                    ("video", "llm", False),
                ):
                    model_id, name = validate_and_resolve_model_id(
                        effective[slot],
                        kind,
                        session,
                        workspace.tenant_id,
                        required=required,
                        config_id=parsed,
                        workspace_id=workspace.id,
                    )
                    model_args[slot + "_uuid"] = model_id
                    model_args[slot + "_name"] = name
                snapshot = _build_memory_config(config, workspace, **model_args)
                return SceneSummaryConfig(
                    config_id=snapshot.config_id,
                    tenant_id=snapshot.tenant_id,
                    llm_model_id=snapshot.llm_model_id,
                    embedding_model_id=snapshot.embedding_model_id,
                    scene_idle_timeout_seconds=snapshot.scene_idle_timeout_seconds,
                    scene_min_chars_to_summary=snapshot.scene_min_chars_to_summary,
                    batch_trigger_count=snapshot.batch_trigger_count,
                )
        except (ConfigurationError, ValueError):
            raise
        except Exception as exc:
            raise ConfigurationError(f"Failed to load configuration {config_id}: {exc}") from exc

    def validate_models(
        self, llm_model_id: UUID, embedding_model_id: UUID, tenant_id: UUID
    ) -> None:
        with self._postgres.session() as session:
            for model_id in (llm_model_id, embedding_model_id):
                model = ModelConfigRepository.get_by_id(session, model_id, tenant_id)
                if model is None or not model.is_active:
                    raise ValueError(f"模型配置不可用: {model_id}")
