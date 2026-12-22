"""Short Redis leases used by upload-only initialization paths."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from redis.exceptions import RedisError

from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError

CONFIGURATION_INIT_TTL_SECONDS = 30
CONFIGURATION_INIT_WAIT_SECONDS = 5


@asynccontextmanager
async def knowledge_configuration_init_lease(
    runtime: ProcessRuntime, knowledge_id: uuid.UUID,
) -> AsyncIterator[None]:
    """Serialize only the first parser-configuration initialization per knowledge base."""
    redis = await runtime.redis.client()
    key = f"kb:configuration:init:{runtime.settings.db_name}:{knowledge_id}"
    lock = redis.lock(
        key,
        timeout=CONFIGURATION_INIT_TTL_SECONDS,
        blocking_timeout=CONFIGURATION_INIT_WAIT_SECONDS,
        thread_local=False,
    )
    try:
        try:
            acquired = await lock.acquire()
        except RedisError as exc:
            raise KnowledgeError.from_code("KB_HTTP_UNAVAILABLE") from exc
        if not acquired:
            raise KnowledgeError.from_code("KB_HTTP_UNAVAILABLE")
        yield
    finally:
        try:
            if await lock.owned():
                await lock.release()
        except RedisError:
            # The short lease has a bounded TTL. The database transaction still
            # decides whether the configuration write is committed.
            pass
