"""Preference-domain lookup preferring the optional enterprise service.

In an enterprise deployment memory-enterprise owns the ontology/app-binding
tables; this adapter asks its internal preference-domain endpoint instead of
reading that schema directly. Without an enterprise service configured it
delegates to the local API-parity lookup (which probes the tables and reports
the community/unsupported deployment).
"""

from __future__ import annotations

import logging

import httpx

from src.application.ports.write.preference import PreferenceDomainLookup
from src.infrastructure.memory_enterprise import MemoryEnterpriseManager

logger = logging.getLogger(__name__)


class MemoryEnterprisePreferenceDomainLookup(PreferenceDomainLookup):
    def __init__(
        self,
        *,
        enterprise: MemoryEnterpriseManager,
        local: PreferenceDomainLookup,
    ) -> None:
        self._enterprise = enterprise
        self._local = local

    def ontology_supported(self) -> bool | None:
        if self._enterprise.enabled:
            # The enterprise service owns the ontology tables; its endpoint
            # reports a failed lookup and the gate degrades there.
            return True
        return self._local.ontology_supported()

    def lookup(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        conversation_id: str,
    ) -> tuple[str | None, bool, bool | None]:
        if not self._enterprise.enabled:
            return self._local.lookup(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                conversation_id=conversation_id,
            )
        try:
            payload = self._enterprise.preference_domain(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                conversation_id=conversation_id,
            )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            logger.warning(
                "memory-enterprise preference domain unavailable error=%s",
                type(exc).__name__,
                exc_info=True,
                extra={
                    "event": "enterprise_preference_domain_failed",
                    "exception_type": type(exc).__name__,
                },
            )
            return None, False, None
        return (
            payload.get("domain"),
            bool(payload.get("is_default_fallback")),
            bool(payload.get("found")),
        )


__all__ = ["MemoryEnterprisePreferenceDomainLookup"]