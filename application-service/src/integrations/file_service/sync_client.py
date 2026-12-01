"""Synchronous client of the file-service internal metadata API.

The admin plane uses this client for metadata reads; runtime code must use the
async ``FileServiceClient`` instead. Response parsing and error mapping are
shared with the async client so both planes report identical business errors.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from typing import Any

import httpx

from ...errors import BizCode, BusinessException
from .client import (
    _METADATA_BATCH_MAX_IDS,
    _METADATA_BATCH_PATH,
    _METADATA_PATH,
    _UNAVAILABLE_MSG,
    FileRecord,
    _parse_metadata_list_response,
    _parse_record_response,
)

logger = logging.getLogger(__name__)


class SyncFileServiceClient:
    """Synchronous client for admin-plane metadata reads."""

    def __init__(
        self,
        base_url: str,
        token: str,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = (base_url or "").strip().rstrip("/")
        self._token = token or ""
        self._transport = transport

    def _ensure_configured(self) -> None:
        if not self._base_url or not self._token:
            raise BusinessException(
                "File service is not configured", BizCode.SERVICE_UNAVAILABLE
            )

    def _headers(
        self, *, tenant_id: uuid.UUID, workspace_id: uuid.UUID | None
    ) -> dict[str, str]:
        # The sync admin plane has no end-user actor, so it never sends
        # X-Actor-Id.
        headers = {
            "X-File-Service-Token": self._token,
            "X-Tenant-Id": str(tenant_id),
        }
        if workspace_id is not None:
            headers["X-Workspace-Id"] = str(workspace_id)
        return headers

    def _new_client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self._base_url,
            # Admin metadata reads are small; write/pool keep the httpx default
            # (5s), which httpx requires as the base of a partial Timeout.
            timeout=httpx.Timeout(5.0, connect=2.0, read=10.0),
            transport=self._transport,
            trust_env=False,  # never route internal calls through an env proxy
        )

    def get_metadata(
        self,
        *,
        tenant_id: uuid.UUID,
        workspace_id: uuid.UUID | None = None,
        file_id: str | uuid.UUID,
    ) -> FileRecord:
        """Read one file record (any status) by id."""

        self._ensure_configured()
        with self._new_client() as client:
            response = self._request(
                client,
                "GET",
                _METADATA_PATH.format(file_id=file_id),
                headers=self._headers(tenant_id=tenant_id, workspace_id=workspace_id),
            )
        return _parse_record_response(
            response, "File metadata read failed", not_found_is_missing=True
        )

    def get_metadata_batch(
        self,
        *,
        tenant_id: uuid.UUID,
        file_ids: Sequence[str | uuid.UUID],
        workspace_id: uuid.UUID | None = None,
        completed_only: bool = True,
    ) -> list[FileRecord]:
        """Read many file records, sliced into whole-batch requests.

        The server caps ``file_ids`` per request, so ids are sent in slices of
        ``_METADATA_BATCH_MAX_IDS``; each request keeps the server's own result
        order and the batch results are concatenated in request order. The
        server omits missing/foreign ids. An empty ``file_ids`` returns ``[]``
        without a network call.
        """

        self._ensure_configured()
        if not file_ids:
            return []
        ids = list(file_ids)
        headers = self._headers(tenant_id=tenant_id, workspace_id=workspace_id)
        records: list[FileRecord] = []
        with self._new_client() as client:
            for start in range(0, len(ids), _METADATA_BATCH_MAX_IDS):
                chunk = ids[start:start + _METADATA_BATCH_MAX_IDS]
                body: dict[str, Any] = {
                    "file_ids": [str(file_id) for file_id in chunk],
                    "completed_only": completed_only,
                }
                if workspace_id is not None:
                    body["workspace_id"] = str(workspace_id)
                response = self._request(
                    client,
                    "POST",
                    _METADATA_BATCH_PATH,
                    headers=headers,
                    json_body=body,
                )
                records.extend(
                    _parse_metadata_list_response(
                        response, "File metadata lookup failed"
                    )
                )
        return records

    def _request(
        self,
        client: httpx.Client,
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        try:
            return client.request(method, path, headers=headers, json=json_body)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            logger.warning(f"File service request failed: {type(exc).__name__}")
            raise BusinessException(
                _UNAVAILABLE_MSG, BizCode.SERVICE_UNAVAILABLE, cause=exc
            ) from exc


__all__ = ["SyncFileServiceClient"]
