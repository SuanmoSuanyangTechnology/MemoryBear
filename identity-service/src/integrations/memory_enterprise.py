"""Outbound client for memory-enterprise's internal ontology-preset faces.

Identity owns the workspace row but not the ontology tables: memory-enterprise
seeds the four preset ontologies (and their scene types, profile fields and
emotion strategies) for a tenant and for each workspace copy. The credential is
the application-service scoped token, the same one used for the
``/internal/v1/apps/ontology-batch`` route.

A workspace whose presets failed to seed is still a valid workspace, so every
failure here degrades to a logged error rather than a raised exception; the
initialization is idempotent and can be replayed with the same IDs.
"""

from __future__ import annotations

import logging
import time
from typing import Any
from uuid import UUID

import httpx

from observability_core.trace import get_trace_id
from src.config import settings

logger = logging.getLogger(__name__)

TENANT_ONTOLOGY_PRESETS_PATH = "/internal/v1/apps/{tenant_id}/ontology-presets"
WORKSPACE_ONTOLOGY_PRESETS_PATH = (
    "/internal/v1/apps/{tenant_id}/workspaces/{workspace_id}/ontology-presets"
)

#: 503 / timeout retry backoff in seconds; retries reuse the same path IDs.
RETRY_DELAYS = (0.5, 1.0)


def _headers(*, tenant_id: UUID) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "X-Internal-Token": settings.MEMORY_ENTERPRISE_APPLICATION_SERVICE_TOKEN,
        "X-Tenant-Id": str(tenant_id),
    }
    trace_id = get_trace_id()
    if trace_id:
        headers["X-Trace-Id"] = trace_id
    return headers


def _timeout() -> httpx.Timeout:
    return httpx.Timeout(
        connect=settings.MEMORY_ENTERPRISE_CONNECT_TIMEOUT_SECONDS,
        read=settings.MEMORY_ENTERPRISE_READ_TIMEOUT_SECONDS,
        write=settings.MEMORY_ENTERPRISE_READ_TIMEOUT_SECONDS,
        pool=settings.MEMORY_ENTERPRISE_CONNECT_TIMEOUT_SECONDS,
    )


def _base_url() -> str:
    return settings.MEMORY_ENTERPRISE_BASE_URL.rstrip("/")


def _post(path: str, *, tenant_id: UUID, transport: httpx.BaseTransport | None) -> dict[str, Any]:
    """POST one preset-initialization route; retries 503 and timeouts."""

    token = settings.MEMORY_ENTERPRISE_APPLICATION_SERVICE_TOKEN
    if not _base_url() or not token:
        raise RuntimeError(
            "MEMORY_ENTERPRISE_BASE_URL/MEMORY_ENTERPRISE_APPLICATION_SERVICE_TOKEN 未配置"
        )

    response: httpx.Response | None = None
    with httpx.Client(timeout=_timeout(), transport=transport) as client:
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                response = client.post(
                    f"{_base_url()}{path}", headers=_headers(tenant_id=tenant_id)
                )
            except httpx.TimeoutException:
                if attempt < len(RETRY_DELAYS):
                    time.sleep(RETRY_DELAYS[attempt])
                    continue
                raise
            if response.status_code == 503 and attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])
                continue
            break

    assert response is not None
    try:
        payload: Any = response.json()
    except ValueError as exc:
        raise RuntimeError("memory-enterprise returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("memory-enterprise returned a malformed envelope")
    code = payload.get("code")
    if not isinstance(code, int):
        code = None
    if not 200 <= response.status_code < 300 or code != 0:
        raise RuntimeError(
            f"memory-enterprise rejected presets: http={response.status_code} "
            f"code={code} msg={payload.get('msg') or payload.get('error') or ''}"
        )
    data = payload.get("data") or {}
    if isinstance(data, dict):
        created = data.get("created_count")
        existing = data.get("existing_count")
        if isinstance(created, int) and isinstance(existing, int) and created + existing != 4:
            logger.warning(
                "[ontology-presets] 计数异常 path=%s created=%s existing=%s",
                path, created, existing,
            )
    return data if isinstance(data, dict) else {}


def initialize_tenant_ontology_presets(
    *, tenant_id: UUID, transport: httpx.BaseTransport | None = None
) -> dict[str, Any]:
    """Seed the tenant-level four presets; raises on failure."""

    return _post(
        TENANT_ONTOLOGY_PRESETS_PATH.format(tenant_id=tenant_id),
        tenant_id=tenant_id,
        transport=transport,
    )


def initialize_workspace_ontology_presets(
    *,
    tenant_id: UUID,
    workspace_id: UUID,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Seed the workspace copy of the four presets; raises on failure."""

    return _post(
        WORKSPACE_ONTOLOGY_PRESETS_PATH.format(
            tenant_id=tenant_id, workspace_id=workspace_id
        ),
        tenant_id=tenant_id,
        transport=transport,
    )


__all__ = [
    "TENANT_ONTOLOGY_PRESETS_PATH",
    "WORKSPACE_ONTOLOGY_PRESETS_PATH",
    "initialize_tenant_ontology_presets",
    "initialize_workspace_ontology_presets",
]
