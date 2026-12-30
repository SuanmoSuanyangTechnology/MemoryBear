"""Memory-config switches the fast-write path reads.

These are per-tenant config columns (``memory_config``), not per-message state, so
the worker reads them itself by ``config_id`` instead of expecting the producer to
copy config flags into every queued payload — a replayed message then still sees
the current setting.

Defaults mirror the API's loader: a NULL/unknown value means "off" for the boolean
switch and the API's ``MemoryConfig`` defaults for the scene policy.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class MemoryConfigRejected(ValueError):
    """The config or one of its model references cannot be used for a write.

    Mirrors the API's config-load contract: an unknown, cross-tenant or inactive
    embedding model is a deterministic failure, not a reason to write a
    Dialogue without a vector.
    """


@dataclass(frozen=True, slots=True)
class MemoryConfigSettings:
    """The subset of ``MemoryConfig`` the fast-write path needs."""

    emotion_enabled: bool = False
    #: The workspace the config belongs to (the API uses this for the activity row).
    workspace_id: str | None = None
    #: Scene-boundary policy; defaults mirror the API's ``MemoryConfig`` schema.
    scene_threshold: float = 0.8
    scene_history_window_size: int = 4
    scene_min_turns: int = 2
    scene_max_turns: int = 10
    scene_idle_timeout_seconds: int = 86400


class WorkspaceModelSlots(Protocol):
    llm: str | None
    embedding: str | None
    vision: str | None
    audio: str | None
    video: str | None


class MemoryConfigReader(Protocol):
    """Read switches and workspace-owned model slots for one memory config."""

    def settings(self, config_id: str) -> MemoryConfigSettings:
        """Return switches and scene policy.

        A missing/invalid config or an unreadable row yields the dataclass
        defaults, matching the API's config-load degradation.
        """
        ...

    def workspace_models(self, config_id: str) -> WorkspaceModelSlots:
        """Return the workspace's model slots.

        A missing config returns all-``None`` slots; the caller falls back to
        the payload snapshot.
        """
        ...

    def tenant_id(self, config_id: str) -> str | None:
        """Return the config's workspace tenant, or ``None`` when unavailable."""
        ...

    def validate_embedding_model(self, config_id: str, model_id: str) -> str:
        """Fail unless the model exists for the config's tenant and is active.

        Returns the model's display name when available so callers can reuse the
        validation query for alert payloads. Raises ``MemoryConfigRejected`` for
        a deterministic rejection; read errors are wrapped by the adapter and
        also fail the unit.
        """
        ...

    def embedding_target(self, config_id: str) -> tuple[str, str] | None:
        """Resolve ``(tenant_id, embedding_model_id)`` from one snapshot.

        Returns ``None`` only when the config or its workspace does not exist —
        a deterministic rejection. Read failures propagate unchanged so the
        caller's retry policy can tell a database outage from a missing row;
        collapsing both into ``None`` would acknowledge a queued write that was
        never indexed.

        Raises ``MemoryConfigRejected`` when the workspace row exists but its
        embedding slot is unset, unknown or inactive.
        """
        ...


__all__ = [
    "MemoryConfigReader",
    "MemoryConfigRejected",
    "MemoryConfigSettings",
    "WorkspaceModelSlots",
]
