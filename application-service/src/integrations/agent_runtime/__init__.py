"""East-west clients for the agent runtime adapter (dsh application plane)."""

from .client import (
    AgentRuntimeClient,
    get_agent_runtime_client,
    set_agent_runtime_client,
)

__all__ = [
    "AgentRuntimeClient",
    "get_agent_runtime_client",
    "set_agent_runtime_client",
]
