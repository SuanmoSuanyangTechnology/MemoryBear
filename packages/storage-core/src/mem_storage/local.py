"""Local filesystem storage using asynchronous file operations."""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import stat
import uuid
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import aiofiles
import aiofiles.os

from .config import LocalStorageConfig
from .errors import StorageDeleteError, StorageDownloadError, StorageUploadError
from .interface import StorageBackend
from .object_keys import ObjectKeyError, ObjectKeyInvalid, ObjectKeyMissing
from .path_safety import UnsafeStorageKey

logger = logging.getLogger(__name__)


class _LocalKeyMissing(ObjectKeyMissing, UnsafeStorageKey):
    """Raised for missing or control-character keys, compatible with both hierarchies."""


class _LocalKeyInvalid(ObjectKeyInvalid, UnsafeStorageKey):
    """Raised for traversal/symlink/invalid keys, compatible with both hierarchies."""

_SUPPORTS_DIR_FD = (
    os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.replace in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
    and hasattr(os, "O_NOFOLLOW")
)
_SYMLINK_ERRNOS = frozenset(
    code for code in (errno.ELOOP, getattr(errno, "EMLINK", None)) if code is not None
)
_DIR_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FILE_READ_NOFOLLOW_FLAGS = (
    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)
_STAGING_CREATE_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def _parse_local_key_parts(file_key: str) -> tuple[str, ...]:
    """Validate ``file_key`` as a safe relative POSIX key and return path segments."""
    if not isinstance(file_key, str) or not file_key:
        raise _LocalKeyMissing("file_key is empty or missing")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in file_key):
        raise _LocalKeyMissing("file_key contains control characters")
    if (
        file_key.startswith("/")
        or file_key.endswith("/")
        or "\\" in file_key
        or ":" in file_key
    ):
        raise _LocalKeyInvalid("file_key must be a relative POSIX path under local storage root")

    parts = file_key.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _LocalKeyInvalid("file_key contains invalid path segments")
    return tuple(parts)


async def _await_uninterruptible[T](
    coro: Coroutine[Any, Any, T],
) -> tuple[T, asyncio.CancelledError | None]:
    """Run ``coro`` to completion even if cancelled, returning ``(result, cancelled)``."""
    task = asyncio.ensure_future(coro)
    cancelled: asyncio.CancelledError | None = None
    while True:
        try:
            result = await asyncio.shield(task)
            return result, cancelled
        except asyncio.CancelledError as exc:
            if task.done():
                if task.cancelled():
                    raise
                return task.result(), exc
            cancelled = exc


async def _open_aiofile_owned(fd: int, mode: str) -> Any:
    """Open ``fd`` with ``aiofiles.open``, closing ``fd`` if opening fails."""
    try:
        return await aiofiles.open(fd, mode)
    except BaseException:
        _close_fd_quietly(fd)
        raise


def _close_fd_quietly(fd: int | None) -> None:
    if fd is not None:
        with suppress(OSError):
            os.close(fd)


def _dir_identity(path_or_fd: Path | int) -> tuple[int, int] | None:
    try:
        st = os.fstat(path_or_fd) if isinstance(path_or_fd, int) else os.stat(path_or_fd)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _cleanup_staging(
    dir_fd: int | None,
    tmp_name: str,
    fallback_path: Path | None,
    fallback_parent_id: tuple[int, int] | None = None,
) -> None:
    if dir_fd is not None:
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                logger.warning("Failed to remove staging file %s: %s", tmp_name, exc)
    elif fallback_path is not None:
        if (
            fallback_parent_id is not None
            and _dir_identity(fallback_path.parent) != fallback_parent_id
        ):
            logger.warning(
                "Skipping staging cleanup for %s because parent directory changed",
                fallback_path,
            )
            return
        try:
            fallback_path.unlink()
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                logger.warning("Failed to remove staging file %s: %s", fallback_path, exc)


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
                logger.warning("Upload cleanup failed: %s", type(exc).__name__)
        raise


class LocalStorage(StorageBackend):
    def __init__(self, config: LocalStorageConfig):
        self.config = config
        self.root_path = config.root_path
        self._ready = False
        self._ready_lock = asyncio.Lock()
        self._resolved_root: Path | None = None
        self._root_identity: tuple[int, int] | None = None

    def _init_root_sync(self) -> None:
        self.root_path.mkdir(parents=True, exist_ok=True)
        resolved = self.root_path.resolve()
        if hasattr(os, "O_NOFOLLOW"):
            try:
                fd = os.open(resolved, _DIR_OPEN_FLAGS)
            except OSError as exc:
                if exc.errno in _SYMLINK_ERRNOS:
                    raise _LocalKeyInvalid(
                        "storage root directory changed or was replaced"
                    ) from exc
                raise
            try:
                self._root_identity = _dir_identity(fd)
            finally:
                _close_fd_quietly(fd)
        else:
            self._root_identity = _dir_identity(resolved)
        self._resolved_root = resolved

    async def _ensure_ready(self) -> None:
        if self._ready:
            return
        async with self._ready_lock:
            if self._ready:
                return
            await asyncio.to_thread(self._init_root_sync)
            self._ready = True

    def _verify_pinned_root(self) -> Path:
        if self._resolved_root is None or self._root_identity is None:
            return self.root_path.resolve()
        pinned = self._resolved_root
        try:
            current_resolved = self.root_path.resolve()
        except RuntimeError as exc:
            raise _LocalKeyInvalid("storage root directory is a symlink loop") from exc
        if current_resolved != pinned:
            raise _LocalKeyInvalid("storage root directory changed or was replaced")
        try:
            st = os.lstat(pinned)
        except OSError as exc:
            raise _LocalKeyInvalid("storage root directory changed or was replaced") from exc
        if stat.S_ISLNK(st.st_mode) or (st.st_dev, st.st_ino) != self._root_identity:
            raise _LocalKeyInvalid("storage root directory changed or was replaced")
        return pinned

    def _assert_within_root(self, candidate: Path) -> Path:
        resolved_root = self._verify_pinned_root()
        try:
            resolved = candidate.resolve()
        except RuntimeError as exc:
            raise _LocalKeyInvalid("file_key resolves through a symlink loop") from exc
        if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
            raise _LocalKeyInvalid("file_key escapes local storage root")
        return resolved

    def _path(self, file_key: str) -> Path:
        parts = _parse_local_key_parts(file_key)
        resolved_root = self._verify_pinned_root()
        lexical = resolved_root.joinpath(*parts)
        self._assert_within_root(lexical)
        return lexical

    def _open_parent_dir_fd(self, dir_parts: tuple[str, ...], *, create: bool) -> int:
        resolved_root = self._verify_pinned_root()
        try:
            current_fd = os.open(resolved_root, _DIR_OPEN_FLAGS)
        except OSError as exc:
            if exc.errno in _SYMLINK_ERRNOS:
                raise _LocalKeyInvalid("storage root directory changed or was replaced") from exc
            raise
        if self._root_identity is not None and _dir_identity(current_fd) != self._root_identity:
            _close_fd_quietly(current_fd)
            raise _LocalKeyInvalid("storage root directory changed or was replaced")
        try:
            for part in dir_parts:
                try:
                    next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=current_fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part, dir_fd=current_fd)
                    except FileExistsError:
                        pass
                    try:
                        next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=current_fd)
                    except OSError as exc:
                        if exc.errno in _SYMLINK_ERRNOS:
                            raise _LocalKeyInvalid(
                                "file_key traverses a symlink directory"
                            ) from exc
                        raise
                except OSError as exc:
                    if exc.errno in _SYMLINK_ERRNOS:
                        raise _LocalKeyInvalid("file_key traverses a symlink directory") from exc
                    raise
                os.close(current_fd)
                current_fd = next_fd
            return current_fd
        except BaseException:
            _close_fd_quietly(current_fd)
            raise

    def _verify_parent_dir_anchored(self, dir_fd: int, dir_parts: tuple[str, ...]) -> None:
        try:
            verify_fd = self._open_parent_dir_fd(dir_parts, create=False)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise _LocalKeyInvalid(
                "file_key parent directory changed or escaped local storage root"
            ) from exc
        try:
            if _dir_identity(dir_fd) != _dir_identity(verify_fd):
                raise _LocalKeyInvalid(
                    "file_key parent directory changed or escaped local storage root"
                )
        finally:
            _close_fd_quietly(verify_fd)

    def _inspect_leaf_in_dir(
        self, dir_fd: int, leaf: str, lexical_path: Path
    ) -> os.stat_result | None:
        try:
            st = os.lstat(leaf, dir_fd=dir_fd)
        except (FileNotFoundError, NotADirectoryError):
            return None
        if stat.S_ISLNK(st.st_mode):
            self._assert_within_root(lexical_path)
        return st

    def _open_staging(
        self, parts: tuple[str, ...], lexical_path: Path
    ) -> tuple[int | None, int, str, Path | None, tuple[int, int] | None]:
        leaf = parts[-1]
        tmp_name = f".tmp-{uuid.uuid4().hex}"
        if _SUPPORTS_DIR_FD:
            dir_fd = self._open_parent_dir_fd(parts[:-1], create=True)
            tmp_fd: int | None = None
            try:
                existing = self._inspect_leaf_in_dir(dir_fd, leaf, lexical_path)
                existing_mode: int | None = None
                if existing is not None and stat.S_ISREG(existing.st_mode):
                    existing_mode = stat.S_IMODE(existing.st_mode) & 0o777
                open_mode = 0o600 if existing_mode is not None else 0o666
                tmp_fd = os.open(tmp_name, _STAGING_CREATE_FLAGS, open_mode, dir_fd=dir_fd)
                if existing_mode is not None:
                    os.fchmod(tmp_fd, existing_mode)
                return dir_fd, tmp_fd, tmp_name, None, None
            except BaseException:
                _close_fd_quietly(tmp_fd)
                _cleanup_staging(dir_fd, tmp_name, None)
                _close_fd_quietly(dir_fd)
                raise

        self._assert_within_root(lexical_path)
        lexical_path.parent.mkdir(parents=True, exist_ok=True)
        self._assert_within_root(lexical_path)
        parent_id = _dir_identity(lexical_path.parent)
        existing_mode = None
        with suppress(OSError):
            st = lexical_path.lstat()
            if stat.S_ISREG(st.st_mode):
                existing_mode = stat.S_IMODE(st.st_mode) & 0o777
        tmp_path = lexical_path.parent / tmp_name
        open_mode = 0o600 if existing_mode is not None else 0o666
        tmp_fd = os.open(tmp_path, _STAGING_CREATE_FLAGS, open_mode)
        try:
            if existing_mode is not None and hasattr(os, "fchmod"):
                os.fchmod(tmp_fd, existing_mode)
            return None, tmp_fd, tmp_name, tmp_path, parent_id
        except BaseException:
            _close_fd_quietly(tmp_fd)
            _cleanup_staging(None, tmp_name, tmp_path, parent_id)
            raise

    def _commit_staging(
        self,
        dir_fd: int | None,
        tmp_name: str,
        parts: tuple[str, ...],
        lexical_path: Path,
        fallback_tmp: Path | None,
        fallback_parent_id: tuple[int, int] | None = None,
    ) -> None:
        leaf = parts[-1]
        if dir_fd is not None:
            self._verify_parent_dir_anchored(dir_fd, parts[:-1])
            self._inspect_leaf_in_dir(dir_fd, leaf, lexical_path)
            os.replace(tmp_name, leaf, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            return
        self._assert_within_root(lexical_path)
        assert fallback_tmp is not None
        if (
            fallback_parent_id is not None
            and _dir_identity(fallback_tmp.parent) != fallback_parent_id
        ):
            raise _LocalKeyInvalid(
                "file_key parent directory changed or escaped local storage root"
            )
        os.replace(fallback_tmp, lexical_path)

    def _open_for_read(self, parts: tuple[str, ...], lexical_path: Path) -> int:
        leaf = parts[-1]
        if _SUPPORTS_DIR_FD:
            try:
                dir_fd = self._open_parent_dir_fd(parts[:-1], create=False)
            except NotADirectoryError as exc:
                raise FileNotFoundError(f"Parent path is not a directory: {lexical_path}") from exc
            try:
                try:
                    return os.open(leaf, _FILE_READ_NOFOLLOW_FLAGS, dir_fd=dir_fd)
                except OSError as exc:
                    if exc.errno not in _SYMLINK_ERRNOS:
                        raise
                # Leaf is a symlink: verify resolved target stays inside root_path
                # and re-open target through verified parent dir_fd.
                resolved_target = self._assert_within_root(lexical_path)
                rel_target = resolved_target.relative_to(self._verify_pinned_root())
                target_parts = rel_target.parts
                if not target_parts:
                    raise _LocalKeyInvalid("file_key escapes local storage root")
                target_dir_fd = self._open_parent_dir_fd(target_parts[:-1], create=False)
                try:
                    return os.open(
                        target_parts[-1], _FILE_READ_NOFOLLOW_FLAGS, dir_fd=target_dir_fd
                    )
                except OSError as exc:
                    if exc.errno in _SYMLINK_ERRNOS:
                        raise _LocalKeyInvalid("file_key traverses a symlink") from exc
                    raise
                finally:
                    _close_fd_quietly(target_dir_fd)
            finally:
                _close_fd_quietly(dir_fd)

        resolved = self._assert_within_root(lexical_path)
        try:
            return os.open(resolved, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
        except NotADirectoryError as exc:
            raise FileNotFoundError(f"Parent path is not a directory: {lexical_path}") from exc

    def _delete_sync(self, parts: tuple[str, ...], lexical_path: Path) -> bool:
        leaf = parts[-1]
        if _SUPPORTS_DIR_FD:
            try:
                dir_fd = self._open_parent_dir_fd(parts[:-1], create=False)
            except (FileNotFoundError, NotADirectoryError):
                return False
            try:
                if self._inspect_leaf_in_dir(dir_fd, leaf, lexical_path) is None:
                    return False
                try:
                    os.unlink(leaf, dir_fd=dir_fd)
                    return True
                except (FileNotFoundError, NotADirectoryError):
                    return False
            finally:
                _close_fd_quietly(dir_fd)

        self._assert_within_root(lexical_path)
        try:
            os.unlink(lexical_path)
            return True
        except (FileNotFoundError, NotADirectoryError):
            return False

    def _exists_sync(self, parts: tuple[str, ...], lexical_path: Path) -> bool:
        leaf = parts[-1]
        if _SUPPORTS_DIR_FD:
            try:
                dir_fd = self._open_parent_dir_fd(parts[:-1], create=False)
            except (FileNotFoundError, NotADirectoryError):
                return False
            try:
                st = self._inspect_leaf_in_dir(dir_fd, leaf, lexical_path)
                if st is None:
                    return False
                if stat.S_ISLNK(st.st_mode):
                    try:
                        os.stat(leaf, dir_fd=dir_fd)
                    except (FileNotFoundError, NotADirectoryError):
                        return False
                return True
            finally:
                _close_fd_quietly(dir_fd)

        self._assert_within_root(lexical_path)
        return lexical_path.exists()

    async def upload(
        self,
        file_key: str,
        content: bytes,
        content_type: str | None = None,
    ) -> str:
        parts = _parse_local_key_parts(file_key)
        await self._ensure_ready()
        lexical_path = await asyncio.to_thread(self._path, file_key)
        dir_fd: int | None = None
        tmp_fd: int | None = None
        tmp_name = ""
        fallback_tmp: Path | None = None
        fallback_parent_id: tuple[int, int] | None = None
        committed = False
        try:
            staged, cancelled = await _await_uninterruptible(
                asyncio.to_thread(self._open_staging, parts, lexical_path)
            )
            dir_fd, tmp_fd, tmp_name, fallback_tmp, fallback_parent_id = staged
            if cancelled is not None:
                raise cancelled

            owned_fd = tmp_fd
            tmp_fd = None
            handle, open_cancelled = await _await_uninterruptible(
                _open_aiofile_owned(owned_fd, "wb")
            )
            close_cancelled: asyncio.CancelledError | None = None
            try:
                if open_cancelled is not None:
                    raise open_cancelled
                await handle.write(content)
                await handle.flush()
            finally:
                _, close_cancelled = await _await_uninterruptible(handle.close())
            if close_cancelled is not None:
                raise close_cancelled

            _, _ = await _await_uninterruptible(
                asyncio.to_thread(
                    self._commit_staging,
                    dir_fd,
                    tmp_name,
                    parts,
                    lexical_path,
                    fallback_tmp,
                    fallback_parent_id,
                )
            )
            committed = True
            return str(lexical_path)
        except BaseException as exc:
            _close_fd_quietly(tmp_fd)
            if not committed and tmp_name:
                _cleanup_staging(dir_fd, tmp_name, fallback_tmp, fallback_parent_id)
            if isinstance(exc, (ObjectKeyError, UnsafeStorageKey, StorageUploadError)):
                raise
            if isinstance(exc, Exception):
                raise StorageUploadError(
                    "Failed to upload file",
                    file_key=file_key,
                ) from exc
            raise
        finally:
            _close_fd_quietly(dir_fd)

    async def upload_stream(
        self,
        file_key: str,
        stream: AsyncIterator[bytes],
        content_type: str | None = None,
    ) -> int:
        parts = _parse_local_key_parts(file_key)
        await self._ensure_ready()
        lexical_path = await asyncio.to_thread(self._path, file_key)
        dir_fd: int | None = None
        tmp_fd: int | None = None
        tmp_name = ""
        fallback_tmp: Path | None = None
        fallback_parent_id: tuple[int, int] | None = None
        committed = False
        try:
            staged, cancelled = await _await_uninterruptible(
                asyncio.to_thread(self._open_staging, parts, lexical_path)
            )
            dir_fd, tmp_fd, tmp_name, fallback_tmp, fallback_parent_id = staged
            if cancelled is not None:
                raise cancelled

            total = 0
            owned_fd = tmp_fd
            tmp_fd = None
            handle, open_cancelled = await _await_uninterruptible(
                _open_aiofile_owned(owned_fd, "wb")
            )
            close_cancelled: asyncio.CancelledError | None = None
            try:
                if open_cancelled is not None:
                    raise open_cancelled
                async for chunk in stream:
                    if not chunk:
                        continue
                    await handle.write(chunk)
                    total += len(chunk)
                await handle.flush()
            finally:
                _, close_cancelled = await _await_uninterruptible(handle.close())
            if close_cancelled is not None:
                raise close_cancelled

            _, _ = await _await_uninterruptible(
                asyncio.to_thread(
                    self._commit_staging,
                    dir_fd,
                    tmp_name,
                    parts,
                    lexical_path,
                    fallback_tmp,
                    fallback_parent_id,
                )
            )
            committed = True
            return total
        except BaseException as exc:
            _close_fd_quietly(tmp_fd)
            if not committed and tmp_name:
                _cleanup_staging(dir_fd, tmp_name, fallback_tmp, fallback_parent_id)
            if isinstance(exc, (ObjectKeyError, UnsafeStorageKey, StorageUploadError)):
                raise
            if isinstance(exc, Exception):
                raise StorageUploadError(
                    "Failed to stream upload file",
                    file_key=file_key,
                ) from exc
            raise
        finally:
            _close_fd_quietly(dir_fd)

    async def download(self, file_key: str) -> bytes:
        parts = _parse_local_key_parts(file_key)
        await self._ensure_ready()
        lexical_path = await asyncio.to_thread(self._path, file_key)
        fd: int | None = None
        try:
            fd, cancelled = await _await_uninterruptible(
                asyncio.to_thread(self._open_for_read, parts, lexical_path)
            )
            if cancelled is not None:
                raise cancelled
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"File not found: {file_key}") from exc
        except (ObjectKeyError, UnsafeStorageKey):
            raise
        except BaseException as exc:
            _close_fd_quietly(fd)
            if isinstance(exc, Exception):
                raise StorageDownloadError(
                    f"Failed to download file: {exc}",
                    file_key=file_key,
                    cause=exc,
                ) from exc
            raise

        try:
            owned_fd = fd
            fd = None
            handle, open_cancelled = await _await_uninterruptible(
                _open_aiofile_owned(owned_fd, "rb")
            )
            close_cancelled: asyncio.CancelledError | None = None
            try:
                if open_cancelled is not None:
                    raise open_cancelled
                data = await handle.read()
            finally:
                _, close_cancelled = await _await_uninterruptible(handle.close())
            if close_cancelled is not None:
                raise close_cancelled
            return data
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
        parts = _parse_local_key_parts(file_key)
        await self._ensure_ready()
        lexical_path = await asyncio.to_thread(self._path, file_key)
        fd: int | None = None
        try:
            fd, cancelled = await _await_uninterruptible(
                asyncio.to_thread(self._open_for_read, parts, lexical_path)
            )
            if cancelled is not None:
                raise cancelled
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"File not found: {file_key}") from exc
        except (ObjectKeyError, UnsafeStorageKey):
            raise
        except BaseException as exc:
            _close_fd_quietly(fd)
            if isinstance(exc, Exception):
                raise StorageDownloadError(
                    f"Failed to stream download file: {exc}",
                    file_key=file_key,
                    cause=exc,
                ) from exc
            raise

        try:
            owned_fd = fd
            fd = None
            handle, open_cancelled = await _await_uninterruptible(
                _open_aiofile_owned(owned_fd, "rb")
            )
            close_cancelled: asyncio.CancelledError | None = None
            try:
                if open_cancelled is not None:
                    raise open_cancelled
                while chunk := await handle.read(chunk_size):
                    yield chunk
            finally:
                _, close_cancelled = await _await_uninterruptible(handle.close())
            if close_cancelled is not None:
                raise close_cancelled
        except FileNotFoundError:
            raise
        except Exception as exc:
            raise StorageDownloadError(
                f"Failed to stream download file: {exc}",
                file_key=file_key,
                cause=exc,
            ) from exc

    async def delete(self, file_key: str) -> bool:
        parts = _parse_local_key_parts(file_key)
        await self._ensure_ready()
        lexical_path = await asyncio.to_thread(self._path, file_key)
        try:
            return await asyncio.to_thread(self._delete_sync, parts, lexical_path)
        except (ObjectKeyError, UnsafeStorageKey):
            raise
        except Exception as exc:
            raise StorageDeleteError(
                "Failed to delete file", file_key=file_key,
            ) from exc

    async def exists(self, file_key: str) -> bool:
        parts = _parse_local_key_parts(file_key)
        await self._ensure_ready()
        lexical_path = await asyncio.to_thread(self._path, file_key)
        return await asyncio.to_thread(self._exists_sync, parts, lexical_path)

    async def get_signed_url(
        self,
        file_key: str,
        expires: int = 3600,
        file_name: str | None = None,
    ) -> None:
        return None
