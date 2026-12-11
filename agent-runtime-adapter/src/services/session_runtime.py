"""Session-level runtime configuration supplied by app/builder bindings.

Plain workbench sessions carry no session-level runtime config: the control
plane merges the global MCP/skill registry into every turn. App-bound and
builder sessions additionally receive an application system prompt, a
resource-bridge MCP server and a skill snapshot at engine-session creation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from ..models.runtime_session import RuntimeSession


@dataclass(frozen=True)
class SessionRuntimeConfig:
    """Resolved once per engine-session creation."""

    system_prompt: str = ""
    model_config_id: str = ""
    require_approval_tools: list[str] | None = None
    skills: list[dict[str, Any]] = field(default_factory=list)


class SessionRuntimeProvider(Protocol):
    """Supplies session-level runtime config for app and builder bindings."""

    async def build(self, row: RuntimeSession) -> SessionRuntimeConfig:
        """Resolve the runtime config (pulls the app bundle for app bindings)."""

    def mcp_servers(
        self, row: RuntimeSession, token: str
    ) -> list[dict[str, Any]]:
        """Session-level MCP servers with the freshly issued bridge token."""


__all__ = ["SessionRuntimeConfig", "SessionRuntimeProvider"]
