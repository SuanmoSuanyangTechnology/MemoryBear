"""Injected worker entry point. No background billing until the usage and pricing adapters exist."""
import asyncio
import logging
from datetime import timedelta
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.billing import ModelBillingDetail as Detail, ModelBillingException as Issue
from ..utils.datetime_utils import to_timestamp_ms, utcnow_naive
from .billing import BillingError, Usage, eligible, snapshot

logger = logging.getLogger(__name__)


class Leases(Protocol):
    """Adapter for the shared usage repository. Every operation must fence by current lease owner."""
    async def scan_overdue(self, limit: int, *, max_retries: int) -> int: ...
    async def claim_pending(self, owner: str, limit: int) -> list[Usage]: ...
    async def claim(self, owner: str, limit: int) -> list[Usage]: ...
    async def renew(self, usage: Usage, owner: str) -> bool: ...
    async def mark_settled(self, session: AsyncSession, usage: Usage, owner: str) -> bool: ...


def validate_leases(leases: Leases) -> None:
    for name in ('claim', 'claim_pending', 'scan_overdue', 'renew', 'mark_settled'):
        if not callable(getattr(leases, name, None)):
            raise ValueError(f'Missing billing lease method: {name}')


class LostLease(Exception):
    pass


class BillingWorker:
    def __init__(self, sessions, leases: Leases, locked_quote, *, deduct, max_retries=5, stream=None):
        self.stream = stream
        if leases is None or not callable(locked_quote) or not callable(deduct) or max_retries < 0:
            raise ValueError('billing adapters or retry policy missing')
        validate_leases(leases)
        self.sessions, self.leases, self.price = sessions, leases, locked_quote
        self.deduct, self.max_retries = deduct, max_retries

    async def _renew(self, u, owner):
        if not await self.leases.renew(u, owner):
            raise LostLease

    async def _prepare(self, u, values):
        async with self.sessions.begin() as db:
            await db.execute(insert(Detail).values(**values).on_conflict_do_nothing(
                index_elements=[Detail.usage_record_id]))
            detail = await db.scalar(select(Detail).where(Detail.usage_record_id == u.usage_record_id))
            if detail is None or any(getattr(detail, k) != v for k, v in values.items()):
                raise BillingError('snapshot_conflict')
            return detail.id, detail.status, detail.ledger_entry_id

    async def _confirm(self, u, owner, detail_id=None, entry_id=None):
        async with self.sessions.begin() as db:
            if not await self.leases.mark_settled(db, u, owner):
                raise LostLease
            row = await db.scalar(select(Detail).where(Detail.usage_record_id == u.usage_record_id)
                                  .with_for_update())
            if row is not None:
                if (row.id != detail_id or row.tenant_id != u.tenant_id or row.status == 'failed'
                        or (row.amount > 0) != (entry_id is not None)
                        or row.ledger_entry_id not in (None, entry_id)):
                    raise BillingError('snapshot_conflict')
                row.ledger_entry_id, row.status = entry_id, 'billed'
            elif detail_id is not None:
                raise BillingError('snapshot_conflict')
            await db.execute(update(Issue).where(Issue.tenant_id == u.tenant_id,
                Issue.usage_record_id == u.usage_record_id, Issue.status.in_(['open', 'retrying']))
                .values(status='resolved'))

    async def _record(self, u, owner, reason):
        # A stale network reply must not reopen another owner's settled charge.
        if not await self.leases.renew(u, owner):
            return 'lost_lease'
        manual = reason not in {'price_unavailable', 'missing_price', 'deduct_failed', 'ledger_config',
                                'batch_unconfirmed', 'invalid_receipt'}
        async with self.sessions.begin() as db:
            # Match _confirm's lock order: detail first, then issue.
            detail = await db.scalar(select(Detail).where(
                Detail.usage_record_id == u.usage_record_id).with_for_update())
            if detail is not None:
                if detail.tenant_id != u.tenant_id or detail.event_id != u.event_id:
                    raise BillingError('snapshot_conflict')
                if detail.status == 'billed' and reason != 'snapshot_conflict':
                    return 'billed'
            stmt = insert(Issue).values(usage_record_id=u.usage_record_id, reason=reason,
                tenant_id=u.tenant_id, event_id=u.event_id, last_error=reason,
                payload={'price_version_id': str(u.price_version_id)})
            await db.execute(stmt.on_conflict_do_nothing())
            issue = await db.scalar(select(Issue).where(Issue.usage_record_id == u.usage_record_id,
                Issue.reason == reason, Issue.status != 'resolved').with_for_update())
            if issue is None:
                # A concurrent resolver closed the issue between INSERT and SELECT.
                return 'resolved'
            if issue.tenant_id != u.tenant_id or issue.event_id != u.event_id:
                raise BillingError('snapshot_conflict')
            if issue.status == 'manual':
                return 'manual'
            issue.retry_count += 1
            exhausted = issue.retry_count > self.max_retries
            if (manual or (reason == 'missing_price' and not u.price_version_id)
                    or (exhausted and reason in {'missing_price', 'price_unavailable', 'ledger_config'})):
                issue.status = 'manual'
                logger.error('Billing requires review usage=%s reason=%s', u.usage_record_id, reason)
            elif issue.retry_count > 1 or issue.retry_count > self.max_retries:
                issue.status = 'retrying'
                if issue.retry_count == self.max_retries + 1:
                    logger.error('Billing slow recovery usage=%s reason=%s', u.usage_record_id, reason)
            if detail is not None and detail.status == 'pending':
                if reason in ('deduct_conflict', 'deduct_failed'):
                    detail.retry_count += 1
                if reason == 'deduct_conflict':
                    detail.status = 'failed'
            return issue.status

    async def process(self, u: Usage, owner: str):
        if not eligible(u):
            return 'ignored'
        try:
            await self._renew(u, owner)
            async with self.sessions() as db:
                issues = (await db.scalars(select(Issue).where(Issue.usage_record_id == u.usage_record_id,
                    Issue.status != 'resolved'))).all()
                if any(i.status == 'manual' or i.tenant_id != u.tenant_id or i.event_id != u.event_id for i in issues):
                    return 'manual'
                if any(i.updated_at + timedelta(seconds=2 ** min(i.retry_count, 8)) > utcnow_naive()
                       for i in issues if i.reason != 'missing_terminal'):
                    return 'deferred'
            if u.status == 'failed':
                # Confirmed failures retain usage evidence only, never a zero-price invoice.
                await self._confirm(u, owner)
                return 'not_charged'
            try:
                quote = await self.price(u)
            except BillingError:
                raise
            except LookupError as exc:
                raise BillingError('missing_price') from exc
            except Exception as exc:
                logger.warning('Price lookup unavailable usage=%s error=%s', u.usage_record_id, type(exc).__name__)
                raise BillingError('price_unavailable') from exc
            values = snapshot(u, quote)
            await self._renew(u, owner)
            detail_id, status, entry_id = await self._prepare(u, values)
            if status == 'failed':
                raise BillingError('deduct_conflict')
            if status == 'pending' and values['amount'] > 0:
                from .billing_client import (DeductionConflict, DeductionUnconfirmed,
                                             InvalidReceipt, LedgerConfigError)
                await self._renew(u, owner)
                payload = dict(tenant_id=str(u.tenant_id), usage_record_id=u.usage_record_id,
                    cutover_version=u.cutover_version, model_name=u.public_model_name,
                    billing_detail_id=str(detail_id), amount=format(values['amount'], 'f'),
                    occurred_at=to_timestamp_ms(u.started_at))
                try:
                    response = await self.deduct(payload)
                except DeductionConflict as exc:
                    raise BillingError('deduct_conflict') from exc
                except InvalidReceipt as exc:
                    raise BillingError('invalid_receipt') from exc
                except LedgerConfigError as exc:
                    raise BillingError('ledger_config') from exc
                except (DeductionUnconfirmed, TimeoutError, ConnectionError) as exc:
                    raise BillingError('deduct_failed') from exc
                except Exception as exc:
                    raise BillingError('invalid_deduction') from exc
                try:
                    entry_id = UUID(str(response['entry_id']))
                except (ValueError, TypeError, KeyError) as exc:
                    raise BillingError('invalid_receipt') from exc
            await self._confirm(u, owner, detail_id, entry_id)
            return 'billed'
        except LostLease:
            return 'lost_lease'
        except BillingError as exc:
            return await self._record(u, owner, exc.reason)

    async def run_once(self, limit: int = 20):
        if not 1 <= limit <= 100:
            raise ValueError('invalid billing batch size')
        # Use separate bounded scans: backlog in one lane must not bury the other two.
        total = 0
        failed = []
        try:
            total += await self.leases.scan_overdue(limit, max_retries=self.max_retries)
        except Exception as exc:
            failed.append(f'scan_overdue:{type(exc).__name__}')
        for lane, claim in (('claim_pending', self.leases.claim_pending), ('claim', self.leases.claim)):
            try:
                total += await self._drain(claim, limit)
            except Exception as exc:
                failed.append(f'{lane}:{type(exc).__name__}')
        if failed:
            logger.error('Billing scans failed: %s', ', '.join(failed))
            if not total:
                raise RuntimeError('Billing scans incomplete')
        return total

    async def _drain(self, claim, limit):
        owner = str(uuid4())
        rows = await claim(owner, limit)
        return await self._process_rows(rows, owner)

    async def _process_rows(self, rows, owner):
        if rows and callable(getattr(self.deduct, 'batch', None)) and hasattr(self.leases, 'fence_batch'):
            from .billing_batch import settle_groups
            return await settle_groups(self, rows, owner)
        return await self._serial(rows, owner)

    async def _serial(self, rows, owner):
        progressed = failures = 0
        for usage in rows:
            try:
                result = await self.process(usage, owner)
                if result in ('billed', 'not_charged', 'open', 'retrying'):
                    progressed += 1
            except Exception as exc:
                failures += 1
                # A failed confirmation transaction leaves pending and unsettled for replay.
                logger.error('Billing transaction interrupted usage=%s error=%s', usage.usage_record_id,
                             type(exc).__name__)
        if failures and not progressed:
            raise RuntimeError('Billing transactions failed')
        return progressed

    async def consume_once(self):
        # Beat already provides the aggregation window. Never block waiting for new arrivals.
        async with asyncio.timeout(3):
            messages = await self.stream.read(200, wait=False)
        await self._consume(messages)

    async def _consume(self, messages):
        if not messages:
            return
        owner = str(uuid4())
        invocations = set(messages.values())
        rows = await self.leases.claim_events(owner, invocations)
        await self._process_rows(rows, owner)
        # One invocation can span multiple rows and even multiple batches.
        pending = await self.leases.unsettled(invocations)
        await self.stream.ack([key for key, inv in messages.items() if inv not in pending])

    async def run(self, poll_seconds: float = 1):
        failures = 0
        loop = asyncio.get_running_loop()
        next_scan = 0.0
        while True:
            try:
                if self.stream is not None:
                    try:
                        async with asyncio.timeout(3):
                            messages = await self.stream.read(200)
                            if messages and len(messages) < 200:
                                # Bound coalescing from the first message, not from the last.
                                window = asyncio.timeout(1)
                                try:
                                    async with window:
                                        while len(messages) < 200:
                                            more = await self.stream.read(200 - len(messages))
                                            if not more or messages.keys() & more.keys():
                                                break
                                            messages.update(more)
                                except TimeoutError:
                                    if not window.expired():
                                        raise
                    except Exception as exc:
                        logger.warning('Billing stream unavailable: %s', type(exc).__name__)
                        next_scan = 0.0
                    else:
                        if loop.time() >= next_scan:
                            next_scan = loop.time() + 60
                            count = await self.run_once(100)
                            if count >= 100:
                                next_scan = 0.0
                        if messages:
                            await self._consume(messages)
                        failures = 0
                        continue
                progressed = await self.run_once()
            except Exception as exc:
                failures = min(failures + 1, 5)
                logger.error('Billing claim failed error=%s', type(exc).__name__)
                await asyncio.sleep(poll_seconds * 2 ** failures)
                continue
            failures = 0
            if not progressed:
                await asyncio.sleep(poll_seconds)
