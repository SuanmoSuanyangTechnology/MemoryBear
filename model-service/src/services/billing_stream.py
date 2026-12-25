"""Best-effort settlement wakeups. PostgreSQL, not Redis, owns billing state."""
import asyncio
import logging
from uuid import UUID, uuid4

from redis.exceptions import ResponseError

from ..config import current_settings
from ..infrastructure.redis import get_async_client

logger = logging.getLogger(__name__)
_GROUP = 'model-billing-v1'


def _stream() -> str:
    return f'{current_settings().model_usage_stream_name}:billing:v1'


async def publish_terminal(invocation_id: UUID) -> None:
    # No DB transaction spans this wait. Trimming or lost wakeups are covered by DB scans.
    try:
        async with asyncio.timeout(0.1):
            client = await get_async_client()
            await client.xadd(_stream(), {'invocation_id': str(invocation_id)},
                              maxlen=100_000, approximate=True)
    except Exception as exc:
        logger.warning('Billing wakeup failed invocation=%s error=%s', invocation_id, type(exc).__name__)


def _text(value):
    return value.decode('ascii') if isinstance(value, bytes) else value


class BillingStream:
    def __init__(self):
        self.consumer = str(uuid4())
        self._ready = False
        self._cursor = '0-0'

    async def read(self, limit: int, *, wait: bool = True) -> dict[str, UUID]:
        if not 1 <= limit <= 200:
            raise ValueError('invalid stream batch size')
        client = await get_async_client()
        key = _stream()
        if not self._ready:
            try:
                # Include messages published before the first worker started.
                await client.xgroup_create(key, _GROUP, id='0-0', mkstream=True)
            except ResponseError as exc:
                if not str(exc).startswith('BUSYGROUP'):
                    raise
            self._ready = True
        try:
            claimed = await client.xautoclaim(key, _GROUP, self.consumer, min_idle_time=60_000,
                                              start_id=self._cursor, count=limit)
            self._cursor = _text(claimed[0])
            entries = list(claimed[1])
            if len(entries) < limit:
                # Redis BLOCK 0 means forever, so omit BLOCK when there is already work.
                fresh = await client.xreadgroup(_GROUP, self.consumer, {key: '>'},
                                                count=limit - len(entries), block=1000 if wait and not entries else None)
                for _, messages in fresh or ():
                    entries.extend(messages)
        except ResponseError as exc:
            if str(exc).startswith('NOGROUP'):
                self._ready = False
                self._cursor = '0-0'
            raise
        result, invalid = {}, []
        for message_id, fields in entries:
            message_id = _text(message_id)
            try:
                raw = fields.get('invocation_id') or fields.get(b'invocation_id')
                result[message_id] = UUID(_text(raw))
            except (AttributeError, TypeError, ValueError):
                invalid.append(message_id)
        if invalid:
            logger.warning('Discarding malformed billing wakeups count=%d', len(invalid))
            await self.ack(invalid)
        return result

    async def ack(self, ids: list[str]) -> None:
        if ids:
            client = await get_async_client()
            await client.xack(_stream(), _GROUP, *ids)
