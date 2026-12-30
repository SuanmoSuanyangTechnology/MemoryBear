"""Internal file API for service-to-service consumers.

Guarded by the static ``X-File-Service-Token`` header in the auth middleware;
``X-Tenant-Id`` / ``X-Workspace-Id`` / ``X-Actor-Id`` carry the caller
identity. JSON responses follow the project envelope, file bytes are streamed
raw. Every record read is scoped to the caller's tenant, and a tenant mismatch
is reported exactly like a missing record so file existence never leaks across
tenants.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from ...auth import Principal
from ...config import settings
from ...errors import BizCode, BusinessException
from ...models.file_metadata_model import FileMetadata
from ...response import ok
from ...services.file_record_service import FileRecordService
from ...services.file_storage_service import (
    FileStorageService,
    get_file_storage_service,
    upload_workspace_file,
)
from ...services.url_signer import generate_signed_url
from ...storage import LocalStorage, MinIOStorage
from ...storage.exceptions import StorageDeleteError, StorageDownloadError, StorageError
from ..deps import require_principal

api_logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/v1/files", tags=["internal-files"])

file_record_service = FileRecordService()

_NOT_FOUND_MSG = "The file does not exist"


class CreatePendingRequest(BaseModel):
    """A record the caller will fill with bytes itself (TTS, sandbox artifacts)."""

    file_name: str = Field(min_length=1, max_length=255)
    file_ext: str | None = Field(default=None, max_length=32)
    content_type: str | None = Field(default=None, max_length=128)
    file_size: int | None = Field(default=None, ge=0)


class CompleteFileRequest(BaseModel):
    file_size: int = Field(ge=0)


class BatchMetadataRequest(BaseModel):
    """Bulk metadata lookup; unparsable ids are skipped by the route."""

    file_ids: list[str] = Field(max_length=200)
    workspace_id: uuid.UUID | None = None
    completed_only: bool = True


def _not_found() -> BusinessException:
    return BusinessException(_NOT_FOUND_MSG, BizCode.NOT_FOUND, 404)


def _tenant_context(principal: Principal) -> tuple[uuid.UUID, uuid.UUID | None]:
    try:
        tenant_id = uuid.UUID(principal.tenant_id)
        workspace_id = (
            uuid.UUID(principal.workspace_id) if principal.workspace_id else None
        )
    except ValueError as e:
        raise BusinessException(
            "Invalid tenant context", BizCode.UNAUTHORIZED, 401) from e
    return tenant_id, workspace_id


async def _get_owned_record(file_id: str, principal: Principal) -> FileMetadata:
    try:
        record_id = uuid.UUID(file_id)
    except ValueError as e:
        raise _not_found() from e
    record = await file_record_service.get(record_id)
    if record is None or str(record.tenant_id) != principal.tenant_id:
        api_logger.warning(f"File not found in database: file_id={file_id}")
        raise _not_found()
    return record


def _upload_payload(record: FileMetadata) -> dict[str, object]:
    return {
        "file_id": str(record.id),
        "file_key": record.file_key,
        "file_name": record.file_name,
        "file_size": record.file_size,
        "content_type": record.content_type,
        "status": record.status,
    }


def _metadata_payload(record: FileMetadata) -> dict[str, object]:
    return {
        "file_id": str(record.id),
        "file_key": record.file_key,
        "file_name": record.file_name,
        "file_ext": record.file_ext,
        "file_size": record.file_size,
        "content_type": record.content_type,
        "status": record.status,
    }


class _MeteredRequestStream:
    """Count request-body bytes and stop pulling once the limit is exceeded.

    ``StorageBackend.upload_stream`` implementations wrap exceptions raised by
    the source iterator into ``StorageUploadError`` (the original is kept as
    ``cause``), so the limit is enforced with a flag instead of an exception:
    the iterator ends early, the backend sees a normal end-of-stream, and the
    route checks ``exceeded`` after the upload returns.
    """

    def __init__(self, stream: AsyncIterator[bytes], max_size: int):
        self._stream = stream
        self._max_size = max_size
        self.total = 0
        self.exceeded = False

    async def iter_chunks(self) -> AsyncIterator[bytes]:
        async for chunk in self._stream:
            self.total += len(chunk)
            if self.total > self._max_size:
                self.exceeded = True
                return
            yield chunk


async def _discard_partial_upload(
    record: FileMetadata,
    storage_service: FileStorageService,
) -> None:
    """Mark the record failed and delete the partial object (best effort)."""
    try:
        await file_record_service.fail(record.id)
    except SQLAlchemyError as exc:
        # Cleanup must not mask the error that is about to be raised.
        api_logger.warning(
            f"Failed to mark file as failed: file_id={record.id}, error={exc}")
    try:
        await storage_service.delete_file(record.file_key)
    except StorageDeleteError as exc:
        api_logger.warning(
            f"Failed to remove partial upload {record.file_key}: {exc}")


@router.post("/upload")
async def upload_internal_file(
    file: Annotated[UploadFile, File()],
    principal: Annotated[Principal, Depends(require_principal)],
    storage_service: Annotated[FileStorageService, Depends(get_file_storage_service)],
):
    """Store one caller-supplied file and return its metadata snapshot."""
    tenant_id, workspace_id = _tenant_context(principal)

    api_logger.info(
        f"Internal upload request: tenant_id={tenant_id}, "
        f"workspace_id={workspace_id}, filename={file.filename}, "
        f"actor_id={principal.user_id}"
    )

    result = await upload_workspace_file(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        file=file,
        storage_service=storage_service,
    )
    record = await file_record_service.get(uuid.UUID(result["file_id"]))
    if record is None:
        api_logger.error(
            f"File record missing after upload: file_id={result['file_id']}")
        raise BusinessException(
            "File record missing after upload", BizCode.INTERNAL_ERROR, 500)

    api_logger.info(
        f"Internal upload successful: file_id={record.id}, "
        f"size={record.file_size}")
    return ok(data=_upload_payload(record), msg="File upload successful")


_SNAPSHOT_KEY_PREFIX = "extract_snapshot/"


def _validate_snapshot_object_key(key: str) -> str:
    if not key or key != key.strip() or "\\" in key or "\x00" in key:
        raise BusinessException(
            "Invalid snapshot object key", BizCode.BAD_REQUEST, 400)
    if not key.startswith(_SNAPSHOT_KEY_PREFIX):
        raise BusinessException(
            "Snapshot object key must start with extract_snapshot/",
            BizCode.BAD_REQUEST, 400)
    if any(part in {"", ".", ".."} for part in key.split("/")):
        raise BusinessException(
            "Invalid snapshot object key", BizCode.BAD_REQUEST, 400)
    return key


@router.put("/snapshot-objects")
async def put_snapshot_object(
    request: Request,
    principal: Annotated[Principal, Depends(require_principal)],
    storage_service: Annotated[FileStorageService, Depends(get_file_storage_service)],
    key: Annotated[str, Query(min_length=1, max_length=1024)],
):
    """Store a pipeline snapshot object at an explicit shared-storage key.

    Internal callers (memory-jobs) own the key layout under
    ``extract_snapshot/``; no FileMetadata row is created because these are
    diagnostic artifacts, not user files.
    """
    tenant_id, _ = _tenant_context(principal)
    object_key = _validate_snapshot_object_key(key)
    content = await request.body()
    if len(content) > settings.max_file_size:
        raise BusinessException(
            f"The object exceeds the {settings.max_file_size} byte limit",
            BizCode.FILE_TOO_LARGE,
        )
    content_type = request.headers.get("content-type") or "application/octet-stream"
    try:
        await storage_service.storage.upload(object_key, content, content_type)
    except StorageError as exc:
        api_logger.error(
            f"Failed to store snapshot object: key={object_key}, error={exc}")
        raise BusinessException(
            "Failed to store snapshot object", BizCode.INTERNAL_ERROR, 500) from exc
    api_logger.info(
        f"Snapshot object stored: key={object_key}, size={len(content)}, "
        f"tenant_id={tenant_id}")
    return ok(
        data={"key": object_key, "size": len(content)},
        msg="Snapshot object stored",
    )


@router.post("/pending")
async def create_pending_file(
    body: CreatePendingRequest,
    principal: Annotated[Principal, Depends(require_principal)],
):
    """Register a pending record; the caller writes the bytes itself."""
    tenant_id, workspace_id = _tenant_context(principal)
    record = await file_record_service.create_pending(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        file_name=body.file_name,
        file_ext=body.file_ext,
        content_type=body.content_type,
        file_size=body.file_size,
    )
    api_logger.info(
        f"Internal pending record created: file_id={record.id}, "
        f"tenant_id={tenant_id}, workspace_id={workspace_id}")
    return ok(data=_metadata_payload(record), msg="File record created")


@router.patch("/{file_id}/complete")
async def complete_internal_file(
    file_id: str,
    body: CompleteFileRequest,
    principal: Annotated[Principal, Depends(require_principal)],
):
    """Mark one tenant-owned record completed with the final written size."""
    record = await _get_owned_record(file_id, principal)
    updated = await file_record_service.complete(record.id, body.file_size)
    if updated is None:
        raise _not_found()
    api_logger.info(
        f"Internal file completed: file_id={updated.id}, "
        f"size={updated.file_size}")
    return ok(data=_metadata_payload(updated), msg="File marked as completed")


@router.patch("/{file_id}/failed")
async def fail_internal_file(
    file_id: str,
    principal: Annotated[Principal, Depends(require_principal)],
):
    """Mark one tenant-owned record failed; the stored object is left untouched."""
    record = await _get_owned_record(file_id, principal)
    updated = await file_record_service.fail(record.id)
    if updated is None:
        raise _not_found()
    api_logger.info(f"Internal file marked as failed: file_id={updated.id}")
    return ok(data=_metadata_payload(updated), msg="File marked as failed")


@router.get("/{file_id}/metadata")
async def get_internal_file_metadata(
    file_id: str,
    principal: Annotated[Principal, Depends(require_principal)],
):
    """Return one file's metadata; cross-tenant ids are reported as missing."""
    record = await _get_owned_record(file_id, principal)
    return ok(
        data=_metadata_payload(record),
        msg="File metadata retrieved successfully",
    )


@router.get("/{file_id}/content")
async def get_internal_file_content(
    file_id: str,
    principal: Annotated[Principal, Depends(require_principal)],
    storage_service: Annotated[FileStorageService, Depends(get_file_storage_service)],
) -> StreamingResponse:
    """Stream the stored bytes with an attachment disposition."""
    record = await _get_owned_record(file_id, principal)
    if record.status != "completed":
        raise _not_found()
    if not await storage_service.file_exists(record.file_key):
        api_logger.warning(
            f"File object missing in storage: file_key={record.file_key}")
        raise BusinessException("File not found", BizCode.NOT_FOUND, 404)

    stream = storage_service.storage.download_stream(record.file_key)
    try:
        # Open the stream before sending headers so a backend failure still
        # produces the project's error envelope instead of a broken 200.
        first_chunk = await stream.__anext__()
    except StopAsyncIteration:
        first_chunk = None
    except FileNotFoundError:
        raise BusinessException("File not found", BizCode.NOT_FOUND, 404) from None
    except StorageDownloadError as e:
        api_logger.error(f"Failed to stream file: {e}")
        raise BusinessException(
            "Failed to retrieve file", BizCode.INTERNAL_ERROR, 500) from e

    async def _body():
        if first_chunk is not None:
            yield first_chunk
        async for chunk in stream:
            yield chunk

    encoded_filename = quote(record.file_name)
    return StreamingResponse(
        _body(),
        media_type=record.content_type or "application/octet-stream",
        headers={
            "Content-Disposition":
                f"attachment; filename*=UTF-8''{encoded_filename}"
        },
    )


@router.post("/metadata")
async def get_internal_files_metadata(
    body: BatchMetadataRequest,
    principal: Annotated[Principal, Depends(require_principal)],
):
    """Return metadata for many tenant-owned files; unknown ids are omitted."""
    tenant_id, _ = _tenant_context(principal)
    file_ids: list[uuid.UUID] = []
    for raw_id in body.file_ids:
        try:
            file_ids.append(uuid.UUID(raw_id))
        except ValueError:
            continue
    records = await file_record_service.get_many(
        file_ids,
        tenant_id=tenant_id,
        workspace_id=body.workspace_id,
        completed_only=body.completed_only,
    )
    return ok(
        data={"files": [_metadata_payload(record) for record in records]},
        msg="File metadata retrieved successfully",
    )


@router.put("/{file_id}/content")
async def put_internal_file_content(
    file_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(require_principal)],
    storage_service: Annotated[FileStorageService, Depends(get_file_storage_service)],
):
    """Store the raw request body for a pending record (streamed write)."""
    record = await _get_owned_record(file_id, principal)
    if record.status != "pending":
        raise BusinessException(
            f"File upload is not pending, status: {record.status}",
            BizCode.STATE_CONFLICT,
            409,
        )

    max_file_size = settings.max_file_size
    meter = _MeteredRequestStream(request.stream(), max_file_size)
    try:
        total = await storage_service.storage.upload_stream(
            record.file_key,
            meter.iter_chunks(),
            record.content_type,
        )
    except Exception as exc:
        api_logger.error(
            f"Failed to store file content: file_id={record.id}, error={exc}")
        await _discard_partial_upload(record, storage_service)
        # Backends may reject the stream before returning: OSS raises on an
        # empty stream and S3/MinIO reject zero-part completion. Classify
        # from the meter so the client still sees the contract status.
        if meter.exceeded:
            raise BusinessException(
                f"The file size exceeds the {max_file_size} byte limit",
                BizCode.FILE_TOO_LARGE,
            ) from exc
        if meter.total == 0:
            raise BusinessException(
                "The file is empty.", BizCode.BAD_REQUEST) from exc
        raise

    if meter.exceeded:
        api_logger.warning(
            f"File content exceeds limit: file_id={record.id}, "
            f"limit={max_file_size}")
        await _discard_partial_upload(record, storage_service)
        raise BusinessException(
            f"The file size exceeds the {max_file_size} byte limit",
            BizCode.FILE_TOO_LARGE,
        )
    if total == 0:
        await _discard_partial_upload(record, storage_service)
        raise BusinessException("The file is empty.", BizCode.BAD_REQUEST)

    updated = await file_record_service.complete(record.id, total)
    if updated is None:
        raise _not_found()
    api_logger.info(
        f"File content stored: file_id={updated.id}, size={updated.file_size}")
    return ok(data=_metadata_payload(updated), msg="File content stored")


@router.get("/{file_id}/url")
async def get_internal_file_url(
    file_id: str,
    principal: Annotated[Principal, Depends(require_principal)],
    storage_service: Annotated[FileStorageService, Depends(get_file_storage_service)],
    expires: Annotated[int | None, Query(ge=1)] = None,
    direct: bool = False,
):
    """Return a tenant-checked access URL for a completed file.

    ``direct=True`` returns the raw object-storage presigned URL for
    model-side video handling (or ``None`` for local storage), matching the
    API's ``MultimodalService._get_video_url``.
    """
    record = await _get_owned_record(file_id, principal)
    if record.status != "completed":
        raise _not_found()

    if expires is None:
        expires = settings.file_url_expires

    try:
        if direct:
            if isinstance(storage_service.storage, LocalStorage):
                url = None
            else:
                url = await storage_service.get_file_url(
                    record.file_key,
                    expires=expires,
                )
            return ok(
                data={
                    "url": url,
                    "expires_in": expires,
                    "file_name": record.file_name,
                },
                msg="File URL generated successfully",
            )

        # MinIO is intranet-only plain HTTP: external model providers cannot
        # fetch a raw presigned URL, so hand out the streamed gateway URL.
        if isinstance(storage_service.storage, (LocalStorage, MinIOStorage)):
            url = generate_signed_url(str(record.id), expires)
        else:
            url = await storage_service.get_file_url(
                record.file_key,
                expires=expires,
                file_name=record.file_name,
            )
    except Exception as exc:
        api_logger.error(
            f"Failed to generate file URL: file_id={record.id}, error={exc}")
        raise BusinessException(
            "Failed to generate file URL", BizCode.INTERNAL_ERROR, 500) from exc

    return ok(
        data={
            "url": url,
            "expires_in": expires,
            "file_name": record.file_name,
        },
        msg="File URL generated successfully",
    )
