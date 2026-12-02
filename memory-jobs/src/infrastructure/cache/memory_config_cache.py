"""Share the API's synchronous, complete memory configuration snapshots."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from contextlib import contextmanager
from uuid import UUID

from redis import Redis

from src.infrastructure.persistence.postgres.memory_config_snapshot import MemoryConfigSnapshot

logger = logging.getLogger(__name__)


def memory_config_cache_key(config_id: UUID) -> str:
    # The API hashes json.dumps({}) with xxh64 after removing self/config_id
    # from the bound arguments. Pin that empty-argument digest for this signature.
    return (
        f"cache:memory_config:{config_id}:MemoryConfigService.load_memory_config:2e1472b57af294d1"
    )


class MemoryConfigCache:
    def __init__(self, client_provider: Callable[[], Redis]) -> None:
        self._client_provider = client_provider
        self._locks: dict[str, tuple[threading.Lock, int]] = {}
        self._guard = threading.Lock()

    @contextmanager
    def _key_lock(self, key: str):
        with self._guard:
            lock, users = self._locks.get(key, (threading.Lock(), 0))
            self._locks[key] = (lock, users + 1)
        try:
            with lock:
                yield
        finally:
            with self._guard:
                _, users = self._locks[key]
                if users == 1:
                    del self._locks[key]
                else:
                    self._locks[key] = (lock, users - 1)

    def _read(self, client: Redis, key: str) -> MemoryConfigSnapshot | None:
        try:
            value = client.get(key)
        except Exception:
            logger.warning("Memory configuration cache read failed", exc_info=True)
            return None
        if value is not None:
            try:
                return MemoryConfigSnapshot.model_validate_json(value)
            except (TypeError, ValueError):
                logger.warning("Invalid memory configuration cache value key=%s", key)
        return None

    def load(
        self, config_id: UUID, fetch: Callable[[], MemoryConfigSnapshot]
    ) -> MemoryConfigSnapshot:
        key = memory_config_cache_key(config_id)
        client = self._client_provider()
        cached = self._read(client, key)
        if cached is not None:
            return cached
        with self._key_lock(key):
            cached = self._read(client, key)
            if cached is not None:
                return cached
            snapshot = fetch()
            try:
                client.set(key, snapshot.model_dump_json(), ex=300)
            except Exception:
                logger.warning("Memory configuration cache write failed", exc_info=True)
            return snapshot
