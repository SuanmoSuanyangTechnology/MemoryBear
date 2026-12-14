"""Local filesystem storage using asynchronous file operations."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path, PureWindowsPath

import aiofiles
import aiofiles.os

from .config import LocalStorageConfig
from .errors import StorageDeleteError, StorageDownloadError, StorageUploadError
from .interface import StorageBackend
from .object_keys import ObjectKeyError, ObjectKeyInvalid, ObjectKeyMissing


def _parse_local_key_parts(file_key: str) -> tuple[str, ...]:
    """Validate ``file_key`` as a safe relative POSIX key and return path segments."""
    if not isinstance(file_key, str) or not file_key:
        raise ObjectKeyMissing("file_key is empty or missing")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in file_key):
        raise ObjectKeyMissing("file_key contains control characters")
    if (
        file_key.startswith("/")
        or file_key.endswith("/")
        or "\\" in file_key
        or PureWindowsPath(file_key).drive
    ):
        raise ObjectKeyInvalid("file_key must be a relative POSIX path under local storage root")

    parts = file_key.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ObjectKeyInvalid("file_key contains invalid path segments")
    return tuple(parts)


def _unlink_quietly(path: Path) -> None:
    """Remove a temporary staging file synchronously without propagating cleanup errors."""
    with suppress(OSError):
        path.unlink()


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

    def _assert_within_root(self, candidate: Path) -> Path:
        resolved_root = self.root_path.resolve()
        try:
            resolved = candidate.resolve()
        except RuntimeError as exc:
            raise ObjectKeyInvalid("file_key resolves through a symlink loop") from exc
        if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
            raise ObjectKeyInvalid("file_key escapes local storage root")
        return resolved

    def _path(self, file_key: str) -> Path:
        parts = _parse_local_key_parts(file_key)
        resolved_root = self.root_path.resolve()
        return self._assert_within_root(resolved_root.joinpath(*parts))

    def _prepare_atomic_parent(self, target_path: Path) -> None:
        self._assert_within_root(target_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        self._assert_within_root(target_path)

    def _commit_atomic_file(self, tmp_path: Path, target_path: Path) -> None:
        self._assert_within_root(target_path)
        os.replace(tmp_path, target_path)

    async def upload(
        self,
        file_key: str,
        content: bytes,
        content_type: str | None = None,
    ) -> str:
        _parse_local_key_parts(file_key)
        await self._ensure_ready()
        path = await asyncio.to_thread(self._path, file_key)
        tmp_path = path.parent / f".tmp-{uuid.uuid4().hex}"
        replaced = False
        try:
            await asyncio.to_thread(self._prepare_atomic_parent, path)
            async with aiofiles.open(tmp_path, "xb") as handle:
                await handle.write(content)
                await handle.flush()
            await asyncio.to_thread(self._commit_atomic_file, tmp_path, path)
            replaced = True
            return str(path)
        except BaseException as exc:
            if not replaced:
                _unlink_quietly(tmp_path)
            if isinstance(exc, (ObjectKeyError, StorageUploadError)):
                raise
            if isinstance(exc, Exception):
                raise StorageUploadError(
                    f"Failed to upload file: {exc}",
                    file_key=file_key,
                    cause=exc,
                ) from exc
            raise

    async def upload_stream(
        self,
        file_key: str,
        stream: AsyncIterator[bytes],
        content_type: str | None = None,
    ) -> int:
        _parse_local_key_parts(file_key)
        await self._ensure_ready()
        path = await asyncio.to_thread(self._path, file_key)
        tmp_path = path.parent / f".tmp-{uuid.uuid4().hex}"
        replaced = False
        try:
            await asyncio.to_thread(self._prepare_atomic_parent, path)
            total = 0
            async with aiofiles.open(tmp_path, "xb") as handle:
                async for chunk in stream:
                    if not chunk:
                        continue
                    await handle.write(chunk)
                    total += len(chunk)
                await handle.flush()
            await asyncio.to_thread(self._commit_atomic_file, tmp_path, path)
            replaced = True
            return total
        except BaseException as exc:
            if not replaced:
                _unlink_quietly(tmp_path)
            if isinstance(exc, (ObjectKeyError, StorageUploadError)):
                raise
            if isinstance(exc, Exception):
                raise StorageUploadError(
                    f"Failed to stream upload file: {exc}",
                    file_key=file_key,
                    cause=exc,
                ) from exc
            raise

    async def download(self, file_key: str) -> bytes:
        _parse_local_key_parts(file_key)
        await self._ensure_ready()
        path = await asyncio.to_thread(self._path, file_key)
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
        _parse_local_key_parts(file_key)
        await self._ensure_ready()
        path = await asyncio.to_thread(self._path, file_key)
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
        _parse_local_key_parts(file_key)
        await self._ensure_ready()
        path = await asyncio.to_thread(self._path, file_key)
        if not await asyncio.to_thread(path.exists):
            return False
        try:
            await aiofiles.os.remove(path)
            return True
        except FileNotFoundError:
            return False
        except Exception as exc:
            raise StorageDeleteError(
                f"Failed to delete file: {exc}",
                file_key=file_key,
                cause=exc,
            ) from exc

    async def exists(self, file_key: str) -> bool:
        _parse_local_key_parts(file_key)
        await self._ensure_ready()
        path = await asyncio.to_thread(self._path, file_key)
        return await asyncio.to_thread(path.exists)

    async def get_signed_url(
        self,
        file_key: str,
        expires: int = 3600,
        file_name: str | None = None,
    ) -> None:
        return None
