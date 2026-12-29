"""Read current owner, workspace configuration and effective models synchronously."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.application.ports.scene_community import (
    SceneCommunityConfig,
    SceneCommunityConfiguration,
)
from src.infrastructure.persistence.postgres.memory_config_snapshot import (
    MemoryConfigSnapshot,
    build_memory_config_snapshot,
)
from src.infrastructure.postgres import PostgresManager
from src.models import (
    EndUser,
    EndUserMerge,
    MemoryConfigRow,
    ModelConfig,
    Workspace,
    WorkspaceDefaultModelPreset,
)

_MODEL_SLOTS = (
    ("embedding", "embedding_model_config_id", True),
    ("llm", "llm_model_config_id", True),
    ("rerank", "rerank_model_config_id", False),
    ("vision", "vision_model_config_id", False),
    ("audio", "audio_model_config_id", False),
    ("video", "video_model_config_id", False),
)


def _merged_user(session: Session, origin_id: UUID) -> EndUser | None:
    # The latest mapping alone decides; do not fall back to an older active target.
    target_id = session.scalar(
        select(EndUserMerge.target_id)
        .where(EndUserMerge.origin_id == origin_id)
        .order_by(EndUserMerge.id.desc())
        .limit(1)
    )
    if target_id is None:
        return None
    return session.scalar(
        select(EndUser).where(EndUser.id == target_id, EndUser.is_active.is_(True)).limit(1)
    )


def resolve_scene_model(
    session: Session,
    raw: str | UUID | None,
    slot: str,
    tenant_id: UUID | None,
    *,
    required: bool,
) -> ModelConfig | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if required:
            raise ValueError(f"{slot.title()} model ID is required")
        return None
    model_id = raw if isinstance(raw, UUID) else UUID(raw.strip())
    model = session.get(ModelConfig, model_id)
    if model is None:
        raise ValueError(f"{slot.title()} model {model_id} not found")
    if tenant_id and not model.is_public and model.tenant_id != tenant_id:
        raise ValueError(f"{slot.title()} model {model_id} belongs to a different tenant")
    if not model.is_active:
        raise ValueError(f"{slot.title()} model {model_id} is inactive")
    return model


class SqlAlchemySceneCommunityConfiguration(SceneCommunityConfiguration):
    def __init__(self, postgres: PostgresManager) -> None:
        self._postgres = postgres

    def resolve_owner(self, end_user_id: str) -> str:
        with self._postgres.session() as session:
            target = _merged_user(session, UUID(end_user_id))
            return str(target.id) if target is not None else end_user_id

    def filter_existing_ids(self, end_user_ids: Sequence[UUID]) -> set[str]:
        if not end_user_ids:
            return set()
        with self._postgres.session() as session:
            return {
                str(user_id)
                for user_id in session.scalars(
                    select(EndUser.id).where(
                        EndUser.id.in_(end_user_ids), EndUser.is_active.is_(True)
                    )
                )
            }

    def load(self, end_user_id: str) -> SceneCommunityConfig | None:
        with self._postgres.session() as session:
            user_uuid = UUID(end_user_id)
            user = session.scalar(
                select(EndUser).where(EndUser.id == user_uuid, EndUser.is_active.is_(True))
            )
            # Ownership is resolved before/after locking. Do not switch owners here.
            if user is None:
                return None
            config_id = session.scalar(
                select(Workspace.memory_config).where(
                    Workspace.id == user.workspace_id, Workspace.is_active.is_(True)
                )
            )
            if config_id is None:
                raise ValueError(f"空间{user.workspace_id}无启用的记忆配置")
            snapshot = self._load_snapshot(session, config_id)
            return SceneCommunityConfig(
                config_id=snapshot.config_id,
                tenant_id=snapshot.tenant_id,
                llm_model_id=snapshot.llm_model_id,
                embedding_model_id=snapshot.embedding_model_id,
                batch_trigger_count=snapshot.batch_trigger_count,
                candidate_community_limit=snapshot.candidate_community_limit,
                compare_all_same_category_communities=(
                    snapshot.compare_all_same_category_communities
                ),
            )

    def _load_snapshot(self, session: Session, config_id: UUID) -> MemoryConfigSnapshot:
        row = session.execute(
            select(MemoryConfigRow, Workspace)
            .join(Workspace, Workspace.id == MemoryConfigRow.workspace_id)
            .where(MemoryConfigRow.config_id == config_id)
        ).one_or_none()
        if row is None:
            raise ValueError(f"记忆配置 {config_id} 不可用")
        config, workspace = row
        preset = None
        if workspace.is_default_config:
            preset = session.scalar(
                select(WorkspaceDefaultModelPreset)
                .where(WorkspaceDefaultModelPreset.singleton_key == "default")
                .limit(1)
            )
        return resolve_workspace_snapshot(session, config, workspace, preset)


def resolve_workspace_snapshot(
    session: Session,
    config: MemoryConfigRow,
    workspace: Workspace,
    preset: WorkspaceDefaultModelPreset | None = None,
) -> MemoryConfigSnapshot:
    """Validate the selected model slots and build the full workspace snapshot."""
    models = {}
    for slot, preset_column, required in _MODEL_SLOTS:
        # A present preset replaces even empty optional model slots.
        raw = getattr(preset, preset_column) if preset is not None else getattr(workspace, slot)
        models[slot] = resolve_scene_model(
            session, raw, slot, workspace.tenant_id, required=required
        )
    return build_memory_config_snapshot(
        memory_config_row=config,
        workspace=workspace,
        **{
            field: value
            for slot, model in models.items()
            for field, value in (
                (f"{slot}_uuid", model.id if model is not None else None),
                (f"{slot}_name", model.name if model is not None else None),
            )
        },
    )
