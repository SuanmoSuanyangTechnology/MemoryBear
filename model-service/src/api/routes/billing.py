"""Internal M7 reads. Only the ledger knows the posting month, not the model clock."""
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.billing import ModelBillingDetail as Detail
from ...models.model_supply import ModelPriceVersion
from ...utils.datetime_utils import to_timestamp_ms
from ..dependencies import Principal, get_async_db
from ..schemas.common import success

router = APIRouter(prefix='/billing', tags=['Billing'])


async def _tenant(request: Request, tenant_id: UUID) -> UUID:
    principal = getattr(request.state, 'principal', None)
    if (getattr(request.state, 'verified_caller_service', None) != 'ops-service'
            or not isinstance(principal, Principal) or principal.tenant_id != tenant_id
            or getattr(request.state, 'verified_auth_type', None) == 'api_key'
            or getattr(request.state, 'is_api_key', False)):
        raise HTTPException(403, 'Billing reads require the verified tenant-scoped ops service')
    return tenant_id


Tenant = Annotated[UUID, Depends(_tenant)]
Database = Annotated[AsyncSession, Depends(get_async_db)]
UsageId = Annotated[int, Query(gt=0, le=2**63 - 1)]


def _wire(row):
    item = dict(row)
    item['amount'] = format(item['amount'], 'f')
    item['created_at'] = to_timestamp_ms(item['created_at'])
    return item


@router.get('/details')
async def details(request: Request, tenant: Tenant, db: Database,
                  usage_record_id: list[UsageId] | None = Query(None),
                  event_id: UUID | None = None, page: int = Query(1, ge=1),
                  pagesize: int = Query(20, ge=1, le=100),
                  after_usage_id: int | None = Query(None, ge=0, le=2**63 - 1),
                  limit: int = Query(200, ge=1, le=200), billed_only: bool = False,
                  start_ms: int | None = Query(None, ge=0, lt=253402300800000),
                  end_ms: int | None = Query(None, ge=0, lt=253402300800000),
                  model_id: str | None = Query(None, min_length=1)):
    """List by tenant, batch by usage IDs, or scan all positive rows independently of posting month."""
    d = Detail
    scope = [d.tenant_id == tenant]
    fields = (d.id, d.tenant_id, d.usage_record_id, d.amount, d.currency, d.status,
              d.ledger_entry_id, d.created_at)
    if (usage_record_id or after_usage_id is not None) and ('page' in request.query_params or 'pagesize' in request.query_params):
        raise HTTPException(400, 'Page parameters cannot be used for reconciliation')
    if after_usage_id is None and 'limit' in request.query_params:
        raise HTTPException(400, 'Limit requires after_usage_id')
    if billed_only and (usage_record_id or after_usage_id is not None or event_id is not None):
        raise HTTPException(400, 'Reconciliation requires all statuses')
    filtered = start_ms is not None or end_ms is not None or model_id is not None
    if filtered and not billed_only:
        raise HTTPException(400, 'Tenant filters require billed_only pagination')
    if after_usage_id is not None:
        if usage_record_id or event_id:
            raise HTTPException(400, 'Reverse scan cannot be restricted to selected events')
        rows = (await db.execute(select(*fields).where(*scope, d.amount > 0,
            d.usage_record_id > after_usage_id).order_by(d.usage_record_id).limit(limit + 1))).mappings().all()
        data = {'items': [_wire(r) for r in rows[:limit]], 'scope': 'all_positive',
                'hasnext': len(rows) > limit}
        if not data['hasnext']:
            # Count once per scan, without the cursor. Late low IDs must invalidate the scan.
            data['positive_count'] = await db.scalar(select(func.count()).select_from(d)
                                                     .where(*scope, d.amount > 0))
        return success(data=data)
    if usage_record_id:
        if len(usage_record_id) > 200 or len(set(usage_record_id)) != len(usage_record_id) or event_id:
            raise HTTPException(400, 'Invalid billing batch')
        rows = (await db.execute(select(*fields).where(*scope, d.usage_record_id.in_(usage_record_id))
                                 .order_by(d.usage_record_id))).mappings().all()
        return success(data={'items': [_wire(r) for r in rows], 'scope': 'batch'})
    if billed_only:
        scope.append(d.status == 'billed')
    if event_id:
        scope.append(d.event_id == event_id)
    if filtered:
        if start_ms is not None and end_ms is not None and start_ms >= end_ms:
            raise HTTPException(400, 'Invalid billing detail period')
        epoch = datetime(1970, 1, 1)
        if start_ms is not None:
            scope.append(d.created_at >= epoch + timedelta(milliseconds=start_ms))
        if end_ms is not None:
            scope.append(d.created_at < epoch + timedelta(milliseconds=end_ms))
        if model_id is not None:
            matches = d.public_model_name == model_id
            try:
                config = UUID(model_id)
            except ValueError:
                pass
            else:
                matches = matches | (d.config_id == config)
            scope.append(matches)
    count = select(func.count()).select_from(d).where(*scope)
    if filtered:
        total, amount, inputs, outputs = (await db.execute(count.add_columns(
            func.sum(d.amount), func.sum(d.input_tokens), func.sum(d.output_tokens)))).one()
    else:
        total = await db.scalar(count)
    query = select(*fields, d.event_id, d.config_id, d.public_model_name,
        d.billing_type, d.business_source, d.usage_details, d.unit_prices, d.input_tokens,
        d.output_tokens, d.price_version_id)
    if billed_only and not filtered:
        query = query.outerjoin(ModelPriceVersion, ModelPriceVersion.id == d.price_version_id).add_columns(
            ModelPriceVersion.version.label('price_version'))
    rows = (await db.execute(query.where(*scope).order_by(d.created_at.desc(), d.id.desc())
        .offset((page - 1) * pagesize).limit(pagesize))).mappings().all()
    # Only the new tenant scope exposes full-precision UTC; legacy readers expect epoch ms.
    items = ([dict(r, amount=format(r['amount'], 'f'), created_at=r['created_at'].isoformat() + 'Z')
              for r in rows] if filtered else [_wire(r) for r in rows])
    data = dict(items=items, page=dict(page=page, pagesize=pagesize, total=total, hasnext=page * pagesize < total))
    if filtered:
        data.update(scope='tenant_details', tenant_id=str(tenant), totals=dict(
            amount=format(amount or Decimal(0), 'f'), input_tokens=int(inputs or 0),
            output_tokens=int(outputs or 0)))
    return success(data=data)


@router.get('/summary')
async def summary(tenant: Tenant, db: Database,
                  status: Literal['pending', 'billed', 'failed'] | None = None,
                  start_ms: int | None = Query(None, ge=0, lt=253402300800000),
                  end_ms: int | None = Query(None, ge=0, lt=253402300800000),
                  group_by: Literal['day_model'] | None = None):
    """Diagnostic totals by currency and status, never a substitute for the ops ledger."""
    d = Detail
    stmt = select(d.currency, d.status, func.count().label('detail_count'),
                  func.count(func.distinct(d.usage_details['invocation_id'].as_string())).label('request_count'),
                  func.sum(d.amount).label('amount'), func.sum(d.input_tokens).label('input_tokens'),
                  func.sum(d.output_tokens).label('output_tokens')).where(d.tenant_id == tenant)
    if status:
        stmt = stmt.where(d.status == status)
    window = {'scope': 'all_periods'}
    if start_ms is not None or end_ms is not None:
        if start_ms is None or end_ms is None or start_ms >= end_ms:
            raise HTTPException(400, 'Invalid billing summary period')
        epoch = datetime(1970, 1, 1)
        stmt = stmt.where(d.created_at >= epoch + timedelta(milliseconds=start_ms),
                          d.created_at < epoch + timedelta(milliseconds=end_ms))
        window = dict(scope='detail_period', start_ms=start_ms, end_ms=end_ms)
    groups = [d.currency, d.status]
    if group_by == 'day_model':
        if status != 'billed' or start_ms is None or end_ms is None or end_ms - start_ms > 366 * 86400000:
            raise HTTPException(400, 'Expected bounded settled billing period')
        # Billing timestamps are naive UTC. Display calendar days in China Standard Time.
        day = (func.date(d.created_at, '+8 hours') if db.get_bind().dialect.name == 'sqlite'
               else func.date(d.created_at + timedelta(hours=8)))
        stmt = stmt.add_columns(day.label('date'), d.public_model_name.label('model_name'))
        groups.extend([day, d.public_model_name])
        window['scope'] = 'day_model'
    rows = (await db.execute(stmt.group_by(*groups).order_by(*groups))).mappings()
    return success(data={'tenant_id': str(tenant), **window,
                         'items': [dict(r, amount=format(r['amount'] or Decimal(0), 'f'),
                                        request_count=int(r['request_count'] or 0),
                                        input_tokens=int(r['input_tokens'] or 0),
                                        output_tokens=int(r['output_tokens'] or 0)) for r in rows]})
