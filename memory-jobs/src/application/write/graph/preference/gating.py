"""Two-level gate deciding whether a write runs the preference branch.

Level 1: the memory config switch ``preference_engine_enabled``.
Level 2: the effective ontology's ``preference_domain`` (agent/workflow rows)
or the source default ``coding`` (service_api/mcp).

Ported from ``api/app/core/memory/storage_services/preference_engine/gating.py``.
"""

from __future__ import annotations

import logging
import uuid

from src.application.ports.write.preference import PreferenceDomainLookup

logger = logging.getLogger(__name__)

API_MCP_PREFERENCE_DOMAIN = "coding"
_SERVICE_API_SOURCES = frozenset({"service_api", "mcp"})
_APP_SCOPED_SOURCES = frozenset({"agent", "workflow"})


def _log(
    workspace_id: str | None,
    conversation_id: str,
    source: str,
    domain: str | None,
    result: str,
    reason: str,
) -> None:
    logger.info(
        "[PreferenceGate] workspace_id=%s conversation_id=%s source=%s "
        "domain=%s result=%s reason=%s",
        workspace_id,
        conversation_id,
        source,
        domain,
        result,
        reason,
    )


def resolve_effective_preference_domain(
    *,
    enabled: bool,
    tenant_id: str | None,
    workspace_id: str | None,
    conversation_id: str,
    source: str,
    lookup: PreferenceDomainLookup,
) -> str | None:
    """Return the preference domain for this write, or ``None`` to skip."""

    if not enabled:
        _log(workspace_id, conversation_id, source, None, "skipped", "engine_disabled")
        return None

    if not workspace_id:
        _log(workspace_id, conversation_id, source, None, "skipped", "workspace_missing")
        return None

    if source in _SERVICE_API_SOURCES:
        _log(
            workspace_id,
            conversation_id,
            source,
            API_MCP_PREFERENCE_DOMAIN,
            "enabled",
            "source_default",
        )
        return API_MCP_PREFERENCE_DOMAIN

    if source not in _APP_SCOPED_SOURCES:
        _log(workspace_id, conversation_id, source, None, "skipped", "unknown_source")
        return None

    ontology_support = lookup.ontology_supported()
    if ontology_support is None:
        _log(
            workspace_id,
            conversation_id,
            source,
            None,
            "skipped",
            "ontology_probe_failed",
        )
        return None
    if ontology_support is False:
        _log(
            workspace_id,
            conversation_id,
            source,
            None,
            "skipped",
            "ontology_unavailable",
        )
        return None

    if not conversation_id:
        _log(
            workspace_id,
            conversation_id,
            source,
            None,
            "skipped",
            "conversation_missing",
        )
        return None

    try:
        uuid.UUID(conversation_id)
    except ValueError:
        _log(
            workspace_id,
            conversation_id,
            source,
            None,
            "skipped",
            "invalid_conversation",
        )
        return None

    domain, is_default_fallback, found = lookup.lookup(
        tenant_id=tenant_id or "",
        workspace_id=workspace_id,
        conversation_id=conversation_id,
    )
    if found is None:
        _log(
            workspace_id,
            conversation_id,
            source,
            None,
            "skipped",
            "conversation_lookup_error",
        )
        return None
    if not found:
        _log(
            workspace_id,
            conversation_id,
            source,
            None,
            "skipped",
            "conversation_missing",
        )
        return None
    if domain is None:
        reason = (
            "default_ontology_missing"
            if is_default_fallback
            else "custom_ontology_not_configured"
        )
        _log(workspace_id, conversation_id, source, None, "skipped", reason)
        return None

    _log(
        workspace_id,
        conversation_id,
        source,
        domain,
        "enabled",
        "default_ontology_fallback" if is_default_fallback else "bound_ontology",
    )
    return domain


__all__ = ["API_MCP_PREFERENCE_DOMAIN", "resolve_effective_preference_domain"]