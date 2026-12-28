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
from src.infrastructure.persistence.postgres.model_refs import (
    ModelRefProblem,
    resolve_model_ref,
)
from src.models import MemoryConfigRow, ModelConfig, Workspace

logger = logging.getLogger(__name__)

_MODEL_SLOTS = (
    ("llm", True),
    ("embedding", True),
    ("vision", False),
    ("audio", False),
    ("video", False),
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
            # Runtime reads the workspace's frozen snapshot columns; the legacy
            # global preset is only a write-time template and is never re-resolved.
            models: dict[str, ModelConfig | None] = {}
            for slot, required in _MODEL_SLOTS:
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
    result = resolve_model_ref(session, raw, tenant_id=tenant_id)
    problem = result.problem
    if problem is None:
        return result.model
    if problem is ModelRefProblem.MISSING:
        if required:
            raise MemoryConfigRejected(f"the workspace has no {slot} model configured")
        return None
    if problem is ModelRefProblem.INVALID:
        raise MemoryConfigRejected(f"invalid {slot} model id: {raw!r}")
    if problem is ModelRefProblem.NOT_FOUND:
        raise MemoryConfigRejected(f"{slot} model not found: {result.model_id}")
    if problem is ModelRefProblem.OTHER_TENANT:
        raise MemoryConfigRejected(
            f"{slot} model {result.model_id} belongs to a different tenant"
        )
    raise MemoryConfigRejected(f"{slot} model {result.model_id} is inactive")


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