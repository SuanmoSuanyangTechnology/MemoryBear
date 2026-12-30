"""Blocking client for the independent file-service.

``file-service`` owns ``file_metadata`` and the storage backend (local/OSS/S3/
MinIO). The graph-write file-preprocessing step asks it for permanent URLs,
tenant-scoped metadata and file bytes instead of reading a copied metadata table
or talking to object storage directly.

Contract mirrors ``memory-profile/src/infrastructure/file_service.py``:
``GET /internal/v1/files/{id}/metadata`` and ``/content`` use the shared
``X-File-Service-Token`` plus tenant/workspace/actor identity headers;
``GET /internal/v1/storage/files/{id}/url`` is the public permanent/signed URL
route.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Mapping
from typing import Any

import httpx

from src.config import JobsSettings

logger = logging.getLogger(__name__)

CONTENT_PATH = "/internal/v1/files/{file_id}/content"
METADATA_PATH = "/internal/v1/files/{file_id}/metadata"
INTERNAL_URL_PATH = "/internal/v1/files/{file_id}/url"
FILE_URL_PATH = "/internal/v1/storage/files/{file_id}/url"
SNAPSHOT_OBJECT_PATH = "/internal/v1/files/snapshot-objects"


def _secret_value(value: object) -> str:
    getter = getattr(value, "get_secret_value", None)
    if callable(getter):
        return str(getter())
    return str(value or "")


class FileServiceError(RuntimeError):
    def __init__(self, detail: str, *, status_code: int = 500) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class FileServiceClient:
    """One lazy, thread-safe file-service client per process."""

    def __init__(
        self,
        settings: JobsSettings,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._token = _secret_value(settings.file_service_internal_token)
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self._settings.file_service_base_url and self._token)

    @property
    def configured(self) -> bool:
        return bool(self._settings.file_service_base_url)

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
        if client is not None:
            client.close()

    def _http(self) -> httpx.Client:
        client = self._client
        if client is not None:
            return client
        with self._lock:
            if self._client is None:
                self._client = httpx.Client(
                    base_url=self._settings.file_service_base_url.rstrip("/"),
                    timeout=httpx.Timeout(
                        connect=2.0,
                        read=self._settings.file_service_read_timeout_seconds,
                        write=self._settings.file_service_write_timeout_seconds,
                        pool=None,
                    ),
                    transport=self._transport,
                    trust_env=False,
                )
            return self._client

    def _headers(
        self,
        *,
        tenant_id: uuid.UUID | str,
        workspace_id: uuid.UUID | str | None,
        actor_id: uuid.UUID | str,
    ) -> dict[str, str]:
        headers = {
            "X-File-Service-Token": self._token,
            "X-Tenant-Id": str(tenant_id),
            "X-Actor-Id": str(actor_id),
        }
        if workspace_id is not None:
            headers["X-Workspace-Id"] = str(workspace_id)
        return headers

    def _ensure_configured(self, *, needs_token: bool = False) -> None:
        if not self._settings.file_service_base_url:
            raise FileServiceError("File service is not configured", status_code=503)
        if needs_token and not self._token:
            raise FileServiceError(
                "FILE_SERVICE_INTERNAL_TOKEN is not configured", status_code=503
            )

    def upload_prediction_pdf(
        self, *, tenant_id: uuid.UUID, workspace_id: uuid.UUID, actor_id: uuid.UUID,
        run_id: uuid.UUID, content: bytes, timeout: float,
    ) -> str:
        self._ensure_configured(needs_token=True)
        try:
            response = self._http().post(
                "/internal/v1/files/upload",
                timeout=httpx.Timeout(timeout, connect=min(timeout, 2.0)),
                headers=self._headers(
                    tenant_id=tenant_id, workspace_id=workspace_id, actor_id=actor_id
                ),
                files={"file": (f"prediction-report-{run_id}.pdf", content, "application/pdf")},
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise FileServiceError(
                f"File service returned HTTP {status}",
                status_code=404 if status == 404 else 502,
            ) from None
        except httpx.HTTPError as exc:
            raise FileServiceError("File service is unavailable", status_code=503) from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise FileServiceError(
                "File service returned an invalid response", status_code=502
            ) from exc
        if not isinstance(payload, Mapping) or payload.get("code") != 0:
            raise FileServiceError("Prediction PDF upload failed", status_code=502)
        data = payload.get("data")
        file_id = data.get("file_id") if isinstance(data, Mapping) else None
        if not isinstance(file_id, str) or not file_id.strip():
            raise FileServiceError("Missing prediction PDF file ID", status_code=502)
        try:
            return str(uuid.UUID(file_id))
        except ValueError as exc:
            raise FileServiceError("Invalid prediction PDF file ID", status_code=502) from exc

    @staticmethod
    def _parse_url(payload: Any) -> str:
        data = (
            payload.get("data")
            if isinstance(payload, Mapping) and payload.get("code") == 0
            else None
        )
        url = data.get("url") if isinstance(data, Mapping) else None
        if not isinstance(url, str) or not url.strip():
            raise FileServiceError(
                "File service returned an invalid URL", status_code=502
            )
        return url

    @staticmethod
    def _parse_direct_url(payload: Any) -> str | None:
        data = (
            payload.get("data")
            if isinstance(payload, Mapping) and payload.get("code") == 0
            else None
        )
        if not isinstance(data, Mapping):
            raise FileServiceError(
                "File service returned an invalid URL", status_code=502
            )
        url = data.get("url")
        if url is None:
            return None
        if not isinstance(url, str) or not url.strip():
            raise FileServiceError(
                "File service returned an invalid URL", status_code=502
            )
        return url

    def get_url(
        self,
        file_id: uuid.UUID,
        *,
        expires: int | None = None,
        permanent: bool = False,
    ) -> str:
        self._ensure_configured()
        params: dict[str, Any] = {}
        if permanent:
            params["permanent"] = "true"
        elif expires is not None:
            params["expires"] = expires
        try:
            response = self._http().get(
                FILE_URL_PATH.format(file_id=file_id), params=params
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise FileServiceError(
                f"File service returned HTTP {status}",
                status_code=404 if status == 404 else 502,
            ) from None
        except httpx.HTTPError as exc:
            raise FileServiceError(
                "File service is unavailable", status_code=503
            ) from exc
        except ValueError as exc:
            raise FileServiceError(
                "File service returned an invalid response", status_code=502
            ) from exc
        return self._parse_url(payload)

    def get_permanent_url(self, file_id: uuid.UUID) -> str:
        return self.get_url(file_id, permanent=True)

    def get_direct_url(
        self,
        file_id: uuid.UUID,
        *,
        tenant_id: uuid.UUID | str,
        workspace_id: uuid.UUID | str | None,
        actor_id: uuid.UUID | str,
        expires: int | None = None,
    ) -> str | None:
        """Raw object-storage URL for a model-side video, or None locally.

        Mirrors the API's ``MultimodalService._get_video_url``: local storage
        has no model-reachable object URL and yields ``None``; remote backends
        yield the storage backend's presigned URL without an attachment
        Content-Disposition. The file-service route is tenant/workspace scoped.
        """

        self._ensure_configured(needs_token=True)
        params: dict[str, Any] = {"direct": "true"}
        if expires is not None:
            params["expires"] = expires
        try:
            response = self._http().get(
                INTERNAL_URL_PATH.format(file_id=file_id),
                params=params,
                headers=self._headers(
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                ),
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise FileServiceError(
                f"File service returned HTTP {status}",
                status_code=404 if status == 404 else 502,
            ) from None
        except httpx.HTTPError as exc:
            raise FileServiceError(
                "File service is unavailable", status_code=503
            ) from exc
        except ValueError as exc:
            raise FileServiceError(
                "File service returned an invalid response", status_code=502
            ) from exc
        return self._parse_direct_url(payload)

    def resolve_permanent_url(self, file_info: Mapping[str, Any]) -> str:
        """Resolve an attachment mapping to a URL; failures degrade to ``""``.

        Mirrors the previous ``FileServiceUploadFileUrlResolver`` contract: a
        remote URL is returned as-is; an uploaded file asks file-service for its
        permanent URL. No reachable URL means the caller skips the attachment.
        """

        url = str(file_info.get("url") or "").strip()
        if url:
            return url
        raw_id = str(file_info.get("upload_file_id") or "").strip()
        if not raw_id:
            return ""
        try:
            file_id = uuid.UUID(raw_id)
        except ValueError:
            return ""
        if not self._settings.file_service_base_url:
            logger.warning(
                "FILE_SERVICE_BASE_URL is not configured; uploaded attachment "
                "skipped: file_id=%s",
                raw_id,
            )
            return ""
        try:
            return self.get_permanent_url(file_id)
        except FileServiceError as exc:
            logger.info(
                "file-service has no permanent URL: file_id=%s status=%s",
                raw_id,
                exc.status_code,
            )
            return ""

    def get_metadata(
        self,
        file_id: uuid.UUID,
        *,
        tenant_id: uuid.UUID | str,
        workspace_id: uuid.UUID | str | None = None,
        actor_id: uuid.UUID | str,
    ) -> dict[str, Any]:
        self._ensure_configured(needs_token=True)
        headers = self._headers(
            tenant_id=tenant_id, workspace_id=workspace_id, actor_id=actor_id
        )
        try:
            response = self._http().get(
                METADATA_PATH.format(file_id=file_id), headers=headers
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise FileServiceError(
                f"File service returned HTTP {status}",
                status_code=404 if status == 404 else 502,
            ) from None
        except httpx.HTTPError as exc:
            raise FileServiceError(
                "File service is unavailable", status_code=503
            ) from exc
        except ValueError as exc:
            raise FileServiceError(
                "File service returned an invalid response", status_code=502
            ) from exc
        data = (
            payload.get("data")
            if isinstance(payload, Mapping) and payload.get("code") == 0
            else None
        )
        if not isinstance(data, Mapping):
            raise FileServiceError(
                "File service returned an invalid response", status_code=502
            )
        return dict(data)

    def upload_snapshot_object(
        self,
        *,
        object_key: str,
        content: bytes,
        tenant_id: uuid.UUID | str,
        workspace_id: uuid.UUID | str | None,
        actor_id: uuid.UUID | str,
        content_type: str = "application/json",
    ) -> None:
        """Store one snapshot object through file-service's storage backend."""

        self._ensure_configured(needs_token=True)
        headers = {
            **self._headers(
                tenant_id=tenant_id, workspace_id=workspace_id, actor_id=actor_id
            ),
            "Content-Type": content_type,
        }
        try:
            response = self._http().put(
                SNAPSHOT_OBJECT_PATH,
                params={"key": object_key},
                content=content,
                headers=headers,
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise FileServiceError(
                f"File service returned HTTP {status}",
                status_code=404 if status == 404 else 502,
            ) from None
        except httpx.HTTPError as exc:
            raise FileServiceError(
                "File service is unavailable", status_code=503
            ) from exc
        except ValueError as exc:
            raise FileServiceError(
                "File service returned an invalid response", status_code=502
            ) from exc
        if not isinstance(payload, Mapping) or payload.get("code") != 0:
            raise FileServiceError(
                "File service rejected snapshot object", status_code=502
            )

    def download(
        self,
        file_id: uuid.UUID,
        *,
        tenant_id: uuid.UUID | str,
        workspace_id: uuid.UUID | str | None = None,
        actor_id: uuid.UUID | str,
    ) -> bytes:
        self._ensure_configured(needs_token=True)
        headers = self._headers(
            tenant_id=tenant_id, workspace_id=workspace_id, actor_id=actor_id
        )
        try:
            response = self._http().get(
                CONTENT_PATH.format(file_id=file_id), headers=headers
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise FileServiceError(
                f"File service returned HTTP {status}",
                status_code=404 if status == 404 else 502,
            ) from None
        except httpx.HTTPError as exc:
            raise FileServiceError(
                "File service is unavailable", status_code=503
            ) from exc
        return response.content


class FileServiceSnapshotUploader:
    """Bind one end user's identity to the snapshot object upload call."""

    def __init__(
        self,
        client: FileServiceClient,
        *,
        tenant_id: uuid.UUID | str,
        workspace_id: uuid.UUID | str | None,
        actor_id: uuid.UUID | str,
    ) -> None:
        self._client = client
        self._tenant_id = tenant_id
        self._workspace_id = workspace_id
        self._actor_id = actor_id

    def upload(
        self,
        *,
        object_key: str,
        content: bytes,
        content_type: str = "application/json",
    ) -> None:
        self._client.upload_snapshot_object(
            object_key=object_key,
            content=content,
            tenant_id=self._tenant_id,
            workspace_id=self._workspace_id,
            actor_id=self._actor_id,
            content_type=content_type,
        )


__all__ = [
    "CONTENT_PATH",
    "FILE_URL_PATH",
    "INTERNAL_URL_PATH",
    "METADATA_PATH",
    "SNAPSHOT_OBJECT_PATH",
    "FileServiceClient",
    "FileServiceError",
    "FileServiceSnapshotUploader",
]
