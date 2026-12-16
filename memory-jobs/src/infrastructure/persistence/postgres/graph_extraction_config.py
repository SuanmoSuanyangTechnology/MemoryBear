"""Read the statement-extraction settings one graph write needs.

The extraction prompts are shaped by config columns, not by anything the
producer knows: granularity, whether the surrounding window is sent, and how much
of it. The API's worker reads them from the loaded ``MemoryConfig``; this adapter
reads the same three columns by ``config_id`` at execution time, so a config
change between queueing and running is honoured.

Unlike the fast-write switches, these cannot degrade to defaults: an unknown
config means there is no model to extract with, and writing a Dialogue nobody
can read back is worse than rejecting the unit.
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
    #: API parity: gates the fast/normal emotion hand-shake (Steps 3.4 and 4.1).
    emotion_enabled: bool = False


class PostgresGraphExtractionConfigReader:
    """Resolve a config's llm model and extraction shape in one query."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def read(self, config_id: str) -> GraphExtractionConfig:
        """Return the extraction settings, or reject the unit.

        A malformed id is rejected before touching the database; a read error
        propagates unchanged so the worker's retry policy — not an empty
        extraction — decides what happens to a transient database failure.
        """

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
            llm_model_id = self._model_id(session, workspace, slot="llm")
            embedding_model_id = self._model_id(
                session, workspace, slot="embedding"
            )

        return GraphExtractionConfig(
            config_id=str(parsed),
            tenant_id=str(workspace.tenant_id),
            llm_model_id=llm_model_id,
            embedding_model_id=embedding_model_id,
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
        )

    @staticmethod
    def _model_id(session: Session, workspace, *, slot: str) -> str:
        """The workspace's ``slot`` model, honouring the default-preset indirection.

        A workspace flagged as the default config takes its models from the
        preset row, which is the same rule the read paths follow.
        """

        if getattr(workspace, "is_default_config", False):
            preset = session.execute(
                sa.select(WorkspaceDefaultModelPreset)
                .where(WorkspaceDefaultModelPreset.singleton_key == "default")
                .limit(1)
            ).scalar_one_or_none()
            model_id = getattr(preset, f"{slot}_model_config_id", None)
        else:
            model_id = getattr(workspace, slot, None)

        if not model_id:
            raise MemoryConfigRejected(f"the workspace has no {slot} model configured")

        exists = session.execute(
            sa.select(ModelConfig.id)
            .where(ModelConfig.id == model_id)
            .limit(1)
        ).scalar_one_or_none()
        if exists is None:
            raise MemoryConfigRejected(f"llm model not found: {model_id}")
        return str(model_id)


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


__all__ = ["GraphExtractionConfig", "PostgresGraphExtractionConfigReader"]
