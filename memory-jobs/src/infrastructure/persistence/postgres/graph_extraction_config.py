"""Read the memory-config fields one graph write needs.

The extraction, chunking, pruning and multimodal file steps are shaped by
``memory_config`` columns and the workspace's model slots, not by anything the
producer knows. The API's worker reads them from the loaded ``MemoryConfig``;
this adapter reads the same columns by ``config_id`` at execution time, so a
config change between queueing and running is honoured.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.orm import Session

from src.application.ports.write.memory_config import MemoryConfigRejected
from src.models import MemoryConfigRow, ModelConfig, Workspace, WorkspaceDefaultModelPreset

logger = logging.getLogger(__name__)

_MODEL_SLOTS = (
    ("llm", "llm_model_config_id", True),
    ("embedding", "embedding_model_config_id", True),
    ("vision", "vision_model_config_id", False),
    ("audio", "audio_model_config_id", False),
    ("video", "video_model_config_id", False),
)


@dataclass(frozen=True, slots=True)
class GraphExtractionConfig:
    """Everything one extraction needs from the config, resolved together."""

    config_id: str
    tenant_id: str
    llm_model_id: str
    embedding_model_id: str
    statement_granularity: int
    include_dialogue_context: bool
    max_dialogue_context_chars: int
    emotion_enabled: bool = False
    workspace_id: str = ""
    chunker_strategy: str = "RecursiveChunker"
    pruning_enabled: bool = False
    pruning_threshold: float = 0.5
    preference_engine_enabled: bool = False
    preference_custom_keywords: tuple[str, ...] = ()
    llm_model_name: str = ""
    embedding_model_name: str = ""
    vision_model_id: str | None = None
    audio_model_id: str | None = None
    video_model_id: str | None = None
    vision_model_name: str = ""
    audio_model_name: str = ""
    video_model_name: str = ""


class PostgresGraphExtractionConfigReader:
    """Resolve a config's models and write-shape settings in one query."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def read(self, config_id: str) -> GraphExtractionConfig:
        try:
            parsed = uuid.UUID(str(config_id))
        except (TypeError, ValueError) as exc:
            raise MemoryConfigRejected(f"invalid config_id: {config_id!r}") from exc

        with self._session_factory() as session:
            row = session.execute(
                sa.select(MemoryConfigRow, Workspace)
                .join(Workspace, MemoryConfigRow.workspace_id == Workspace.id)
                .where(MemoryConfigRow.config_id == parsed)
                .limit(1)
            ).first()
            if row is None:
                raise MemoryConfigRejected(f"memory config not found: {config_id}")
            config_row, workspace = row
            preset = None
            if workspace.is_default_config:
                preset = session.execute(
                    sa.select(WorkspaceDefaultModelPreset)
                    .where(WorkspaceDefaultModelPreset.singleton_key == "default")
                    .limit(1)
                ).scalar_one_or_none()
            models: dict[str, ModelConfig | None] = {}
            for slot, preset_column, required in _MODEL_SLOTS:
                if preset is not None:
                    raw = getattr(preset, preset_column, None)
                else:
                    raw = getattr(workspace, slot, None)
                models[slot] = _resolve_model(
                    session, raw, slot, workspace.tenant_id, required=required
                )

        llm = models["llm"]
        embedding = models["embedding"]
        assert llm is not None and embedding is not None
        vision = models.get("vision")
        audio = models.get("audio")
        video = models.get("video")
        return GraphExtractionConfig(
            config_id=str(parsed),
            tenant_id=str(workspace.tenant_id),
            workspace_id=str(workspace.id),
            llm_model_id=str(llm.id),
            embedding_model_id=str(embedding.id),
            llm_model_name=llm.name,
            embedding_model_name=embedding.name,
            statement_granularity=_as_int(
                getattr(config_row, "statement_granularity", None), 2
            ),
            include_dialogue_context=_as_bool(
                getattr(config_row, "include_dialogue_context", None)
            ),
            max_dialogue_context_chars=_as_int(
                getattr(config_row, "max_context", None), 1000
            ),
            emotion_enabled=_as_bool(getattr(config_row, "emotion_enabled", None)),
            preference_engine_enabled=_as_bool(
                getattr(config_row, "preference_engine_enabled", None)
            ),
            preference_custom_keywords=tuple(
                getattr(config_row, "preference_custom_keywords", None) or ()
            ),
            chunker_strategy=(
                getattr(config_row, "chunker_strategy", None) or "RecursiveChunker"
            ),
            pruning_enabled=(
                bool(config_row.pruning_enabled)
                if getattr(config_row, "pruning_enabled", None) is not None
                else False
            ),
            pruning_threshold=_as_float(
                getattr(config_row, "pruning_threshold", None), 0.5
            ),
            vision_model_id=str(vision.id) if vision is not None else None,
            audio_model_id=str(audio.id) if audio is not None else None,
            video_model_id=str(video.id) if video is not None else None,
            vision_model_name=vision.name if vision is not None else "",
            audio_model_name=audio.name if audio is not None else "",
            video_model_name=video.name if video is not None else "",
        )


def _resolve_model(
    session: Session,
    raw: object,
    slot: str,
    tenant_id: uuid.UUID,
    *,
    required: bool,
) -> ModelConfig | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if required:
            raise MemoryConfigRejected(f"the workspace has no {slot} model configured")
        return None
    try:
        model_id = raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise MemoryConfigRejected(f"invalid {slot} model id: {raw!r}") from exc
    model = session.get(ModelConfig, model_id)
    if model is None:
        raise MemoryConfigRejected(f"{slot} model not found: {model_id}")
    if tenant_id and not model.is_public and model.tenant_id != tenant_id:
        raise MemoryConfigRejected(
            f"{slot} model {model_id} belongs to a different tenant"
        )
    if not model.is_active:
        raise MemoryConfigRejected(f"{slot} model {model_id} is inactive")
    return model


def _as_bool(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "t", "yes", "y", "on"}


def _as_int(value: object, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: object, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


__all__ = ["GraphExtractionConfig", "PostgresGraphExtractionConfigReader"]