"""Blocking client for the optional memory-enterprise service.

The open build has no enterprise tables. An enterprise deployment runs the
closed-source ``memory-enterprise`` service, which owns those tables and their
migrations, and points this worker at it — so the worker never reads a schema it
does not own.

Calls authenticate with the deployment-wide **shared internal token**: every
request carries ``X-Internal-Token: $MEMORY_INTERNAL_TOKEN`` and the tenant it
acts for in ``X-Tenant-Id`` (memory-enterprise's shared-token branch has no JWT
claims, so the header is the tenant context). memory-profile, memory-jobs and
memory-enterprise all read the same ``MEMORY_INTERNAL_TOKEN``.

This module is transport and lifecycle only: it raises on failure. The
best-effort policy (degrade instead of failing the task) lives in the adapters
that implement an application port, such as
``MemoryEnterpriseSceneNames``.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

import httpx

from src.application.ports.field_backfill import BackfillScope
from src.config import JobsSettings
from src.domain.shared.ids import TenantId

logger = logging.getLogger(__name__)

#: Scene-name resolution endpoint on the enterprise service.
SCENE_NAMES_PATH = "/internal/v1/ontology/scene-names"
TENANT_SCENE_NAMES_PATH = "/internal/v1/ontology/tenant-scene-names"
#: Preference-domain lookup for one conversation's app ontology binding.
PREFERENCE_DOMAIN_PATH = "/internal/v1/ontology/preference-domain"
#: Per-tenant memory limits (plan quota + purchased resource packs).
MEMORY_LIMITS_PATH = "/internal/v1/quota/tenants/{tenant_id}/memory-limits"
#: Extraction-failure alert receiver (memory-jobs fast writes).
EXTRACTION_ALERTS_PATH = "/internal/v1/notifications/extraction-alerts"
#: Re-embed terminal failure/completion alert receivers (memory-jobs rebuild).
REEMBED_FAILURE_ALERTS_PATH = "/internal/v1/notifications/reembed-failure-alerts"
REEMBED_SUCCESS_ALERTS_PATH = "/internal/v1/notifications/reembed-success-alerts"
#: Read-only backfill scope verification on the enterprise service.
FIELD_BACKFILL_SCOPE_PATH = "/internal/v1/ontology/field-backfill-scope"

def _secret_value(value: object) -> str:
    """Read a plain string or a ``SecretStr`` without importing pydantic here."""

    getter = getattr(value, "get_secret_value", None)
    if callable(getter):
        return str(getter())
    return str(value or "")


class MemoryEnterpriseManager:
    """Lazily-created, thread-safe HTTP client for the enterprise service."""

    def __init__(
        self,
        settings: JobsSettings,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self._transport = transport
        self._token = _secret_value(settings.memory_internal_token)
        if settings.memory_enterprise_base_url and not self._token:
            logger.warning(
                "memory-enterprise is configured but MEMORY_INTERNAL_TOKEN is "
                "missing; enterprise calls will degrade as unavailable"
            )
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        """Whether an enterprise service is configured at all.

        A configured URL without the shared token is still "enabled": calls fail
        with ``ValueError`` so the adapters degrade as *unavailable* (unknown
        quota, stored scene keys kept) instead of mistaking the misconfiguration
        for "no subscription" or "scenes deleted".
        """

        return bool(self.settings.memory_enterprise_base_url)

    @property
    def initialized(self) -> bool:
        return self._client is not None

    def service_headers(self) -> dict[str, str]:
        """Service-wide operations have no tenant until candidates are enumerated."""
        if not self._token:
            raise ValueError("MEMORY_INTERNAL_TOKEN is required for memory-enterprise calls")
        return {"X-Internal-Token": self._token}

    def _auth_headers(
        self, *, tenant_id: UUID | str, workspace_id: UUID | str | None = None
    ) -> dict[str, str]:
        """Authenticate one call and state the tenant it acts for.

        The shared-token branch has no claims, so memory-enterprise reads the
        tenant from ``X-Tenant-Id`` (and the workspace from ``X-Workspace-Id``
        when the caller knows it).
        """

        headers = self.service_headers()
        headers["X-Tenant-Id"] = str(tenant_id)
        if workspace_id:
            headers["X-Workspace-Id"] = str(workspace_id)
        return headers

    def client(self) -> httpx.Client:
        client = self._client
        if client is not None:
            return client
        with self._lock:
            if self._client is None:
                self._client = httpx.Client(
                    base_url=self.settings.memory_enterprise_base_url.rstrip("/"),
                    timeout=self.settings.memory_enterprise_timeout_seconds,
                    transport=self._transport,
                )
            return self._client
    # 回调/ontology/field-backfill-scope确定字段状态
    def backfill_scope(
        self, tenant_id: UUID, workspace_id: UUID, run_id: str, user: UUID | None = None
    ) -> BackfillScope:
        """Verify a registered backfill run or page item with the field owner.

        Raises on a transport failure or an unusable payload; the caller treats
        a failed lookup as "do not write" and never as a deleted field. The
        tenant and workspace travel as ``X-Tenant-Id`` / ``X-Workspace-Id``.
        """

        if not self.enabled:
            raise ValueError("Field backfill scope service is unavailable")
        response = self.client().post(
            FIELD_BACKFILL_SCOPE_PATH,
            json={"run_id": run_id, "end_user_id": str(user) if user else None},
            headers=self._auth_headers(tenant_id=tenant_id, workspace_id=workspace_id),
        )
        response.raise_for_status()
        payload: Any = response.json()

        if not isinstance(payload, dict):
            raise ValueError(
                f"Invalid field backfill scope response: {type(payload).__name__}"
            )
        keys = ("matches", "active")
        if not all(isinstance(payload.get(key), bool) for key in keys):
            raise ValueError("Invalid field backfill scope response")
        return BackfillScope(**{key: payload[key] for key in keys})

    def scene_names(
        self, scene_ids: Sequence[UUID], tenant_id: TenantId
    ) -> Mapping[str, str]:
        """Resolve ``scene_type_id`` → scene name for one tenant.

        Raises on a transport failure or an unusable payload; the adapter decides
        how a caller should degrade. The tenant travels as ``X-Tenant-Id``, so
        the service scopes the lookup to that tenant's own scenes plus the
        shared system default; a caller can never enumerate another tenant's
        scenes through this path.
        """

        return self._fetch_scene_names(SCENE_NAMES_PATH, scene_ids, tenant_id)

    def own_scene_names(self, scene_ids: Sequence[UUID], tenant_id: UUID) -> dict[str, str]:
        """Resolve a single batch of tenant-owned scenes."""
        return self._fetch_scene_names(TENANT_SCENE_NAMES_PATH, scene_ids, tenant_id)

    def _fetch_scene_names(
        self, path: str, scene_ids: Sequence[UUID], tenant_id: UUID | TenantId
    ) -> dict[str, str]:
        response = self.client().post(
            path,
            json={"scene_ids": [str(scene_id) for scene_id in scene_ids]},
            headers=self._auth_headers(tenant_id=str(tenant_id)),
        )
        response.raise_for_status()
        payload: Any = response.json()

        names = payload.get("names") if isinstance(payload, dict) else None
        if not isinstance(names, dict):
            raise ValueError(
                "memory-enterprise returned an unexpected payload: "
                f"{type(names).__name__}"
            ) from None
        return {
            key: value
            for key, value in names.items()
            if isinstance(key, str) and isinstance(value, str)
        }

    def report_extraction_alert(
        self,
        *,
        tenant_id: UUID | str,
        workspace_id: UUID | str,
        end_user_id: UUID | str,
        operation_id: str,
        error_code: str,
        stage: str,
        impact: str,
        model_type: str,
        model_name: str | None = None,
    ) -> Mapping[str, Any]:
        """Persist one extraction-failure alert and dispatch its emit task.

        The tenant travels only as ``X-Tenant-Id``, the credential context: this
        metric carries no tenant in its payload because the monolith reports it
        without one, and the obligation id the notification worker recomputes is
        derived from the stored value. Sending a tenant the monolith does not
        send would make the same failure dedupe as two obligations.

        Raises on a transport failure or an unusable payload; the adapter
        decides how a fast write should degrade.
        """

        response = self.client().post(
            EXTRACTION_ALERTS_PATH,
            json={
                "workspace_id": str(workspace_id),
                "end_user_id": str(end_user_id),
                "operation_id": operation_id,
                "error_code": error_code,
                "stage": stage,
                "impact": impact,
                "model_type": model_type,
                "model_name": model_name or "",
            },
            headers=self._auth_headers(
                tenant_id=tenant_id, workspace_id=workspace_id
            ),
            timeout=self.settings.memory_enterprise_alert_timeout_seconds,
        )
        response.raise_for_status()
        payload: Any = response.json()

        if not isinstance(payload, dict):
            raise ValueError(
                "memory-enterprise returned an unexpected payload: "
                f"{type(payload).__name__}"
            ) from None
        code = payload.get("code")
        if isinstance(code, bool) or not isinstance(code, int) or code != 0:
            raise ValueError(
                "memory-enterprise rejected the extraction alert: "
                f"code={code} msg={payload.get('msg')}"
            )
        data = payload.get("data")
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("obligation_id"), str)
            or not data["obligation_id"].strip()
            or not isinstance(data.get("created"), bool)
            or not isinstance(data.get("dispatched"), bool)
        ):
            raise ValueError(
                "memory-enterprise returned an unexpected extraction alert payload: "
                f"data={type(data).__name__}"
            )
        return data

    def report_reembed_failure(
        self,
        *,
        tenant_id: UUID | str,
        job_id: str,
        workspace_id: UUID | str,
        reason_code: str,
        old_model_name: str | None,
        new_model_name: str | None,
        total_end_users: int,
        failed_end_users: int,
        total_nodes: int,
        processed_nodes: int,
        failed_nodes: int,
        error: str | None,
        failed_at_ms: int,
    ) -> Mapping[str, Any]:
        """Persist one terminal-failure alert in the enterprise notification center."""

        return self._post_alert(
            REEMBED_FAILURE_ALERTS_PATH,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            body={
                "job_id": str(job_id),
                "workspace_id": str(workspace_id),
                "reason_code": reason_code,
                "old_model_name": old_model_name or "",
                "new_model_name": new_model_name or "",
                "total_end_users": int(total_end_users),
                "failed_end_users": int(failed_end_users),
                "total_nodes": int(total_nodes),
                "processed_nodes": int(processed_nodes),
                "failed_nodes": int(failed_nodes),
                "error": error or "",
                "failed_at_ms": int(failed_at_ms),
            },
            label="reembed failure",
        )

    def report_reembed_success(
        self,
        *,
        tenant_id: UUID | str,
        job_id: str,
        workspace_id: UUID | str,
        old_model_name: str | None,
        new_model_name: str | None,
        total_end_users: int,
        total_nodes: int,
        processed_nodes: int,
        completed_at_ms: int,
    ) -> Mapping[str, Any]:
        """Persist one completion alert in the enterprise notification center."""

        return self._post_alert(
            REEMBED_SUCCESS_ALERTS_PATH,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            body={
                "job_id": str(job_id),
                "workspace_id": str(workspace_id),
                "old_model_name": old_model_name or "",
                "new_model_name": new_model_name or "",
                "total_end_users": int(total_end_users),
                "total_nodes": int(total_nodes),
                "processed_nodes": int(processed_nodes),
                "completed_at_ms": int(completed_at_ms),
            },
            label="reembed success",
        )

    def _post_alert(
        self,
        path: str,
        *,
        tenant_id: UUID | str,
        workspace_id: UUID | str,
        body: dict[str, Any],
        label: str,
    ) -> Mapping[str, Any]:
        response = self.client().post(
            path,
            json=body,
            headers=self._auth_headers(
                tenant_id=tenant_id, workspace_id=workspace_id
            ),
            timeout=self.settings.memory_enterprise_timeout_seconds,
        )
        response.raise_for_status()
        payload: Any = response.json()
        if not isinstance(payload, dict):
            raise ValueError(
                "memory-enterprise returned an unexpected payload: "
                f"{type(payload).__name__}"
            )
        code = payload.get("code")
        if isinstance(code, bool) or not isinstance(code, int) or code != 0:
            raise ValueError(
                f"memory-enterprise rejected the {label} alert: "
                f"code={code} msg={payload.get('msg')}"
            )
        data = payload.get("data")
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("obligation_id"), str)
            or not data["obligation_id"].strip()
            or not isinstance(data.get("created"), bool)
            or not isinstance(data.get("dispatched"), bool)
        ):
            raise ValueError(
                f"memory-enterprise returned an unexpected {label} alert payload: "
                f"data={type(data).__name__}"
            )
        return data

    def memory_limits(
        self, tenant_id: UUID, *, require_code: bool = False
    ) -> Mapping[str, Any]:
        """The tenant's memory limits, split by source (plan vs resource packs).

        Raises on a transport failure or an unusable payload. The service answers
        HTTP 200 even for a business error, so a non-zero ``code`` is a failure
        here too: treating the empty ``data`` as "no subscription" would silently
        downgrade the tenant to the free plan. The tenant travels both in the
        path and in ``X-Tenant-Id``. Automatic forgetting requires an explicit
        integer success code before using the response for deletion.
        """

        response = self.client().get(
            MEMORY_LIMITS_PATH.format(tenant_id=str(tenant_id)),
            headers=self._auth_headers(tenant_id=tenant_id),
        )
        response.raise_for_status()
        payload: Any = response.json()

        if not isinstance(payload, dict):
            raise ValueError(
                "memory-enterprise returned an unexpected payload: "
                f"{type(payload).__name__}"
            ) from None
        code = payload.get("code")
        if code not in (0, None) or (require_code and type(code) is not int):
            raise ValueError(
                f"memory-enterprise quota error: code={code} msg={payload.get('msg')}"
            )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ValueError(
                "memory-enterprise returned an unexpected payload: "
                f"data={type(data).__name__}"
            ) from None
        return data

    def preference_domain(
        self,
        *,
        tenant_id: UUID | str,
        workspace_id: UUID | str,
        conversation_id: UUID | str,
    ) -> Mapping[str, Any]:
        """Resolve one conversation app's preference domain on the enterprise service.

        Raises on a transport failure or an unusable payload; the adapter decides
        how the write gate degrades. The tenant and workspace travel as headers so
        the service scopes the conversation/app lookup to that boundary.
        """

        response = self.client().get(
            PREFERENCE_DOMAIN_PATH,
            params={"conversation_id": str(conversation_id)},
            headers=self._auth_headers(
                tenant_id=tenant_id, workspace_id=workspace_id
            ),
        )
        response.raise_for_status()
        payload: Any = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("found"), bool):
            raise ValueError(
                "memory-enterprise returned an unexpected preference-domain payload"
            )
        domain = payload.get("domain")
        if domain is not None and not isinstance(domain, str):
            raise ValueError(
                "memory-enterprise returned an invalid preference domain: "
                f"{type(domain).__name__}"
            )
        fallback = payload.get("is_default_fallback")
        if not isinstance(fallback, bool):
            raise ValueError(
                "memory-enterprise returned an invalid default-fallback flag"
            )
        return {
            "found": payload["found"],
            "domain": domain,
            "is_default_fallback": fallback,
        }

    def reset_after_fork(self) -> None:
        """A forked child must not reuse the parent's connection pool."""
        client, self._client = self._client, None
        if client is not None:
            client.close()

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            client.close()
