"""Read the memory config's fast-write switches from PostgreSQL.

Mirrors the API's load path (``app/services/memory_config_service.py``):

* ``emotion_enabled``: ``bool(row) if row is not None else False``;
* scene policy: the config column, or the API's ``MemoryConfig`` default when
  the column is NULL.

A missing row and a failed read both degrade to the defaults, which is the outcome
the API reaches when the config cannot be loaded.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable

import sqlalchemy as sa
from sqlalchemy.orm import Session

from src.application.ports.write.memory_config import (
    MemoryConfigRejected,
    MemoryConfigSettings,
)
from src.infrastructure.persistence.postgres.model_refs import (
    ModelRefProblem,
    resolve_model_ref,
)
from src.models import MemoryConfigRow, Workspace

logger = logging.getLogger(__name__)


def _as_bool(value: object) -> bool:
    return bool(value) if value is not None else False


def _as_int(value: object, default: int) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _as_float(value: object, default: float) -> float:
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


class _WorkspaceModels:
    def __init__(self, row):
        self.llm, self.embedding, self.vision, self.audio, self.video = (
            getattr(row, name, None)
            for name in ("llm", "embedding", "vision", "audio", "video")
        )


def _workspace_model_row(session, parsed):
    return session.execute(
        sa.select(Workspace)
        .join(MemoryConfigRow, MemoryConfigRow.workspace_id == Workspace.id)
        .where(MemoryConfigRow.config_id == parsed)
        .limit(1)
    ).scalar_one_or_none()


class PostgresMemoryConfigReader:
    """Implements ``MemoryConfigReader`` over ``memory_config``."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def workspace_models(self, config_id: str):
        try:
            parsed = uuid.UUID(str(config_id))
            with self._session_factory() as session:
                row = _workspace_model_row(session, parsed)
            return _WorkspaceModels(row) if row is not None else _WorkspaceModels(None)
        except Exception as exc:  # noqa: BLE001 - caller falls back to the payload
            logger.warning(
                "workspace model slots lookup failed: config_id=%s error=%s",
                config_id,
                exc,
            )
            return _WorkspaceModels(None)

    def tenant_id(self, config_id: str) -> str | None:
        """The workspace tenant the API's ``MemoryConfig`` carries."""

        try:
            parsed = uuid.UUID(str(config_id))
        except (TypeError, ValueError):
            return None
        try:
            with self._session_factory() as session:
                value = session.execute(
                    sa.select(Workspace.tenant_id)
                    .join(MemoryConfigRow, MemoryConfigRow.workspace_id == Workspace.id)
                    .where(MemoryConfigRow.config_id == parsed)
                    .limit(1)
                ).scalar_one_or_none()
        except Exception as exc:  # noqa: BLE001 - caller falls back to the payload
            logger.warning(
                "workspace tenant lookup failed: config_id=%s error=%s",
                config_id,
                exc,
            )
            return None
        return str(value) if value is not None else None

    def validate_embedding_model(self, config_id: str, model_id: str) -> str:
        """API parity: the model must exist for this tenant and be active.

        Returns the model's display name for the Embedding alert caller.
        """

        try:
            config_uuid = uuid.UUID(str(config_id))
            model_uuid = uuid.UUID(str(model_id))
        except (TypeError, ValueError) as exc:
            raise MemoryConfigRejected("invalid embedding model id") from exc
        try:
            with self._session_factory() as session:
                row = _workspace_model_row(session, config_uuid)
                if row is None or row.tenant_id is None:
                    raise MemoryConfigRejected(
                        f"workspace tenant not found for config {config_uuid}"
                    )
                result = resolve_model_ref(session, model_uuid, tenant_id=row.tenant_id)
        except MemoryConfigRejected:
            raise
        except Exception as exc:  # noqa: BLE001 - API fails the task on read errors
            # Keep the traceback: a connection failure and an unavailable model
            # are both fatal here (the fast unit is acks_late=False), but the log
            # must still show which one happened.
            logger.exception(
                "embedding model validation read failed: config_id=%s", config_uuid
            )
            raise MemoryConfigRejected(
                f"embedding model validation failed: {type(exc).__name__}"
            ) from exc
        if result.problem in (
            ModelRefProblem.MISSING,
            ModelRefProblem.INVALID,
            ModelRefProblem.NOT_FOUND,
            ModelRefProblem.OTHER_TENANT,
        ):
            raise MemoryConfigRejected(
                f"embedding model {model_uuid} is not available for this workspace"
            )
        if result.problem is ModelRefProblem.INACTIVE:
            raise MemoryConfigRejected(f"embedding model {model_uuid} is inactive")
        if result.model is None:
            raise MemoryConfigRejected(
                f"embedding model {model_uuid} is not available for this workspace"
            )
        return str(result.model.name or "")

    def embedding_target(self, config_id: str) -> tuple[str, str] | None:
        """Resolve the tenant and embedding model from one session.

        Both values feed the embedding factory, so they must come from the same
        snapshot: reading them through separate sessions (``tenant_id`` +
        ``workspace_models``) can pair a tenant with a model that was never
        active for it. Read failures are not caught here — the RAG unit classifies
        them as transient and retries, whereas collapsing them into "not found"
        would acknowledge a queued write that was never indexed.

        Returns ``None`` only when the config/workspace row is missing, and
        raises ``MemoryConfigRejected`` when the row exists but the embedding
        slot is unset, unknown or inactive.
        """

        parsed = uuid.UUID(str(config_id))
        with self._session_factory() as session:
            workspace = _workspace_model_row(session, parsed)
            if workspace is None:
                return None
            tenant = workspace.tenant_id
            if tenant is None:
                raise MemoryConfigRejected(
                    f"workspace tenant not found for config {parsed}"
                )
            result = resolve_model_ref(session, workspace.embedding, tenant_id=tenant)
            if result.problem in (ModelRefProblem.MISSING, ModelRefProblem.INVALID):
                raise MemoryConfigRejected(
                    f"embedding model not configured for config {parsed}"
                )
            if result.problem in (ModelRefProblem.NOT_FOUND, ModelRefProblem.OTHER_TENANT):
                raise MemoryConfigRejected(
                    f"embedding model {result.model_id} is not available for this workspace"
                )
            if result.problem is ModelRefProblem.INACTIVE:
                raise MemoryConfigRejected(
                    f"embedding model {result.model_id} is inactive"
                )
            if result.model_id is None:
                raise MemoryConfigRejected(
                    f"embedding model not configured for config {parsed}"
                )
            return str(tenant), str(result.model_id)

    def settings(self, config_id: str) -> MemoryConfigSettings:
        try:
            parsed = uuid.UUID(str(config_id))
        except (TypeError, ValueError):
            logger.warning("memory config: invalid config_id=%r", config_id)
            return MemoryConfigSettings()
        try:
            with self._session_factory() as session:
                row = session.execute(
                    sa.select(
                        MemoryConfigRow.emotion_enabled,
                        MemoryConfigRow.workspace_id,
                        MemoryConfigRow.scene_threshold,
                        MemoryConfigRow.scene_history_window_size,
                        MemoryConfigRow.scene_min_turns,
                        MemoryConfigRow.scene_max_turns,
                        MemoryConfigRow.scene_idle_timeout_seconds,
                    )
                    .where(MemoryConfigRow.config_id == parsed)
                    .limit(1)
                ).first()
        except Exception as exc:  # noqa: BLE001 - a config read must not fail a write
            logger.warning(
                "memory config lookup failed: config_id=%s error=%s", config_id, exc
            )
            return MemoryConfigSettings()
        if row is None:
            return MemoryConfigSettings()
        defaults = MemoryConfigSettings()
        return MemoryConfigSettings(
            emotion_enabled=_as_bool(row.emotion_enabled),
            workspace_id=(
                str(row.workspace_id) if getattr(row, "workspace_id", None) else None
            ),
            scene_threshold=_as_float(
                getattr(row, "scene_threshold", None), defaults.scene_threshold
            ),
            scene_history_window_size=_as_int(
                getattr(row, "scene_history_window_size", None),
                defaults.scene_history_window_size,
            ),
            scene_min_turns=_as_int(
                getattr(row, "scene_min_turns", None), defaults.scene_min_turns
            ),
            scene_max_turns=_as_int(
                getattr(row, "scene_max_turns", None), defaults.scene_max_turns
            ),
            scene_idle_timeout_seconds=_as_int(
                getattr(row, "scene_idle_timeout_seconds", None),
                defaults.scene_idle_timeout_seconds,
            ),
        )


__all__ = ["PostgresMemoryConfigReader"]
