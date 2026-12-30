"""Redis invalidation of the read path's semantic-rebuild degrade cache.

The API caches ``should_degrade_semantic`` under
``cache:reembed_degrade:{end_user_id}:...`` and the profile-owned cache uses
``cache:reembed_degrade:profile:{end_user_id}:{workspace}:{model}``. Both must
be dropped as soon as an end_user finishes rebuilding so semantic retrieval
resumes without waiting for the 60s TTL. Missing Redis is non-fatal.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from src.application.ports.reembed import ReembedDegradeCache

logger = logging.getLogger(__name__)


def _escape_glob(value: str) -> str:
    """Escape Redis SCAN MATCH glob metacharacters without changing key names."""

    return "".join(f"\\{ch}" if ch in "\\*?[]" else ch for ch in value)


class RedisReembedDegradeCache(ReembedDegradeCache):
    def __init__(self, client_provider: Callable[[], Any]) -> None:
        self._client_provider = client_provider

    def invalidate(self, end_user_id: str) -> None:
        try:
            client = self._client_provider()
            if client is None:
                return
            safe_end_user_id = _escape_glob(end_user_id)
            # These two prefixes are written by different owners:
            # cache:reembed_degrade:{end_user_id}:... by the API and
            # cache:reembed_degrade:profile:{end_user_id}:... by memory-profile.
            # Keep both in sync with their key builders.
            patterns = (
                f"cache:reembed_degrade:{safe_end_user_id}:*",
                f"cache:reembed_degrade:profile:{safe_end_user_id}:*",
            )
            for pattern in patterns:
                batch: list[str] = []
                try:
                    for key in client.scan_iter(match=pattern, count=500):
                        batch.append(key)
                        if len(batch) >= 500:
                            client.unlink(*batch)
                            batch.clear()
                finally:
                    if batch:
                        try:
                            client.unlink(*batch)
                        except Exception:  # noqa: BLE001 - never mask the scan error
                            logger.warning(
                                "[MemoryReembed] degrade cache batch delete "
                                "failed: end_user=%s count=%s",
                                end_user_id,
                                len(batch),
                                exc_info=True,
                            )
        except Exception:  # noqa: BLE001 - cache invalidation is best effort
            logger.warning(
                "[MemoryReembed] degrade cache invalidation failed: end_user=%s",
                end_user_id,
                exc_info=True,
            )


__all__ = ["RedisReembedDegradeCache"]
