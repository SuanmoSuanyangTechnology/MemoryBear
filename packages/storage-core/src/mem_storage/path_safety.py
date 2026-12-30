"""Filesystem path validation for storage keys."""

from __future__ import annotations

import re
from pathlib import Path


class UnsafeStorageKey(ValueError):
    """Raised when a storage key could escape the configured root."""


_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")


def validate_storage_key(root: Path, file_key: str) -> Path:
    """Resolve a storage key and require it to stay below ``root``.

    Storage keys are portable relative POSIX paths. Existing symlink components
    are resolved before the containment check so a link cannot redirect a write,
    read, or delete outside the storage root.
    """

    if not isinstance(file_key, str) or not file_key or "\x00" in file_key:
        raise UnsafeStorageKey("storage key is invalid")
    if any(ord(char) < 32 or ord(char) == 127 for char in file_key):
        raise UnsafeStorageKey("storage key is invalid")
    if "\\" in file_key or file_key.startswith("/") or _DRIVE_PREFIX.match(file_key):
        raise UnsafeStorageKey("storage key must be relative")

    parts = [part for part in file_key.split("/") if part not in {"", "."}]
    if not parts or ".." in parts:
        raise UnsafeStorageKey("storage key contains an invalid path segment")

    resolved_root = root.resolve(strict=False)
    resolved_path = resolved_root.joinpath(*parts).resolve(strict=False)
    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise UnsafeStorageKey("storage key escapes storage root") from exc
    return resolved_path
