"""PostgreSQL lookup behind the preference write gate (API parity).

Ports the SQL and caching rules of
``api/app/core/memory/storage_services/preference_engine/gating.py`` to the
worker's blocking session factory.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.application.ports.write.preference import PreferenceDomainLookup

logger = logging.getLogger(__name__)

_ONTOLOGY_PROBE_SQL = sa.text(
    """
    SELECT to_regclass('public.ontology') IS NOT NULL
       AND to_regclass('public.app_ontology_binding') IS NOT NULL
       AND EXISTS (
           SELECT 1 FROM information_schema.columns
           WHERE table_name = 'conversations'
             AND column_name = 'app_id'
       )
    """
)

_APP_PREFERENCE_DOMAIN = sa.text(
    """
    SELECT CASE
               WHEN o.ontology_id IS NULL
                   THEN (SELECT d.preference_domain FROM ontology d
                         WHERE d.tenant_id IS NULL AND d.is_system_default IS TRUE
                         ORDER BY d.created_at ASC LIMIT 1)
               ELSE o.preference_domain
           END AS preference_domain,
           o.ontology_id IS NULL AS is_default_fallback
    FROM apps a
    LEFT JOIN app_ontology_binding b ON b.app_id = a.id AND b.is_deleted IS FALSE
    LEFT JOIN ontology o ON o.ontology_id = b.ontology_id
    WHERE a.id = COALESCE(
        CAST(:app_id AS uuid),
        (SELECT app_id FROM conversations WHERE id = CAST(:conversation_id AS uuid))
    )
      AND a.workspace_id = :workspace_id
      AND a.is_active IS TRUE
    """
)

_ONTOLOGY_NEGATIVE_TTL_SECONDS = 60.0


class PostgresPreferenceDomainLookup(PreferenceDomainLookup):
    """Resolve app-bound preference domains and probe ontology support."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        deployment_mode: str = "community",
    ) -> None:
        self._session_factory = session_factory
        self._deployment_mode = deployment_mode
        self._lock = threading.Lock()
        self._ontology_state: tuple[bool, float] | None = None

    def ontology_supported(self) -> bool | None:
        if self._deployment_mode != "community":
            with self._lock:
                self._ontology_state = (True, time.monotonic())
            return True

        now = time.monotonic()
        with self._lock:
            state = self._ontology_state
        if state is not None:
            supported, checked_at = state
            if supported or now - checked_at < _ONTOLOGY_NEGATIVE_TTL_SECONDS:
                return supported

        try:
            with self._session_factory() as session:
                supported = bool(session.execute(_ONTOLOGY_PROBE_SQL).scalar())
        except SQLAlchemyError:
            logger.warning("[PreferenceGate] ontology table probe failed", exc_info=True)
            return None
        with self._lock:
            self._ontology_state = (supported, now)
        return supported

    def lookup(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        conversation_id: str,
    ) -> tuple[str | None, bool, bool | None]:
        del tenant_id  # local API-parity query scopes by workspace, like the API
        try:
            params: dict[str, Any] = {
                "workspace_id": uuid.UUID(str(workspace_id)),
                "conversation_id": uuid.UUID(str(conversation_id)),
                "app_id": None,
            }
            with self._session_factory() as session:
                row = session.execute(_APP_PREFERENCE_DOMAIN, params).first()
        except (SQLAlchemyError, ValueError, TypeError):
            logger.exception(
                "[PreferenceGate] app domain query failed conversation_id=%s",
                conversation_id,
            )
            return None, False, None
        if row is None:
            return None, False, False
        return row[0], bool(row[1]), True


__all__ = [
    "PostgresPreferenceDomainLookup",
    "_APP_PREFERENCE_DOMAIN",
    "_ONTOLOGY_PROBE_SQL",
]