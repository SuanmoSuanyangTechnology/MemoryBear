"""Local filesystem storage using asynchronous file operations."""

from __future__ import annotations

import asyncio
import logging
import os
import stat
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiofiles
import aiofiles.os

from .config import LocalStorageConfig
from .errors import StorageDeleteError, StorageDownloadError, StorageUploadError
from .interface import StorageBackend
from .path_safety import validate_storage_key


def _existing_mode(path: Path) -> int | None:
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        return None


@asynccontextmanager
async def atomic_write(path: Path):
    """Publish a complete file at a validated local path, preserving any prior file on failure."""
    await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
    temporary = path.parent / f".tmp-{uuid.uuid4().hex}"
    created = False
    try:
        mode = await asyncio.to_thread(_existing_mode, path)
        async with aiofiles.open(temporary, "xb") as handle:
            created = True
            yield handle
        if mode is not None:
            await asyncio.to_thread(os.chmod, temporary, mode)
        await aiofiles.os.replace(temporary, path)
    except BaseException:
        if created:
            try:
                await asyncio.to_thread(temporary.unlink, missing_ok=True)
            except OSError as exc:
                logging.getLogger(__name__).warning("Upload cleanup failed: %s", type(exc).__name__)
        raise


class LocalStorage(StorageBackend):
    def __init__(self, config: LocalStorageConfig):
        self.config = config
        self.root_path = config.root_path
        self._ready = False
        self._ready_lock = asyncio.Lock()

    async def _ensure_ready(self) -> None:
        if self._ready:
            return
        async with self._ready_lock:
            if self._ready:
                return
            await asyncio.to_thread(
                self.root_path.mkdir,
                parents=True,
                exist_ok=True,
            )
            self._ready = True

    def _path(self, file_key: str) -> Path:
        return validate_storage_key(self.root_path, file_key)

    async def upload(
        self,
        file_key: str,
        content: bytes,
        content_type: str | None = None,
    ) -> str:
        await self._ensure_ready()
        path = self._path(file_key)
        try:
            async with atomic_write(path) as handle:
                await handle.write(content)
            return str(path)
        except Exception as exc:
            raise StorageUploadError(
                "Failed to upload file", file_key=file_key,
            ) from exc

    async def upload_stream(
        self,
        file_key: str,
        stream: AsyncIterator[bytes],
        content_type: str | None = None,
    ) -> int:
        await self._ensure_ready()
        path = self._path(file_key)
        try:
            total = 0
            async with atomic_write(path) as handle:
                async for chunk in stream:
                    if not chunk:
                        continue
                    await handle.write(chunk)
                    total += len(chunk)
            return total
        except Exception as exc:
            raise StorageUploadError(
                "Failed to stream upload file", file_key=file_key,
            ) from exc

    async def download(self, file_key: str) -> bytes:
        await self._ensure_ready()
        path = self._path(file_key)
        if not await asyncio.to_thread(path.exists):
            raise FileNotFoundError(f"File not found: {file_key}")
        try:
            async with aiofiles.open(path, "rb") as handle:
                return await handle.read()
        except FileNotFoundError:
            raise
        except Exception as exc:
            raise StorageDownloadError(
                f"Failed to download file: {exc}",
                file_key=file_key,
                cause=exc,
            ) from exc

    async def download_stream(
        self,
        file_key: str,
        chunk_size: int = 64 * 1024,
    ) -> AsyncIterator[bytes]:
        await self._ensure_ready()
        path = self._path(file_key)
        if not await asyncio.to_thread(path.exists):
            raise FileNotFoundError(f"File not found: {file_key}")
        try:
            async with aiofiles.open(path, "rb") as handle:
                while chunk := await handle.read(chunk_size):
                    yield chunk
        except FileNotFoundError:
            raise
        except Exception as exc:
            raise StorageDownloadError(
                f"Failed to stream download file: {exc}",
                file_key=file_key,
                cause=exc,
            ) from exc

    async def delete(self, file_key: str) -> bool:
        await self._ensure_ready()
        path = self._path(file_key)
        if not await asyncio.to_thread(path.exists):
            return False
        try:
            await aiofiles.os.remove(path)
            return True
        except FileNotFoundError:
            return False
        except Exception as exc:
            raise StorageDeleteError(
                "Failed to delete file", file_key=file_key,
            ) from exc

    async def exists(self, file_key: str) -> bool:
        await self._ensure_ready()
        return await asyncio.to_thread(self._path(file_key).exists)

    async def get_signed_url(
        self,
        file_key: str,
        expires: int = 3600,
        file_name: str | None = None,
    ) -> None:
        return None
