"""M6: shared worker HTTP pool and model-service signing identity, no client retries."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
from auth_sdk.schema import UserContext
from auth_sdk.token import LocalTokenIssuer
from pydantic import BaseModel, Field, StrictBool, StrictInt


class DeductionConflict(RuntimeError):
    """Only an explicit ledger conflict stops automatic replay."""


class DeductionUnconfirmed(RuntimeError):
    """Keep the detail pending and let the worker replay the same identifiers."""


class _Deduction(BaseModel, extra='forbid'):
    tenant_id: UUID
    billing_detail_id: UUID
    usage_record_id: StrictInt = Field(gt=0, le=2**63 - 1)
    cutover_version: StrictInt = Field(gt=0, le=2**63 - 1)
    occurred_at: StrictInt = Field(gt=0, le=253402300799999)
    model_name: str = Field(min_length=1, max_length=255)
    amount: str = Field(pattern=r'^(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,12})?$')


class _Receipt(BaseModel):
    entry_id: UUID
    balance_after: str = Field(pattern=r'^-?(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,12})?$')
    idempotent_replay: StrictBool


@asynccontextmanager
async def billing_client(base_url: str, issuer: LocalTokenIssuer, *, transport=None):
    """Host supplies a trusted ops origin and dedicated issuer at worker startup."""
    url = httpx.URL(base_url)
    if (not url.host or url.scheme not in ('https', 'http') or url.userinfo or url.query
            or url.fragment or url.path != '/' or not issuer or issuer.issuer != 'model-service'
            or not issuer.private_key or not issuer.kid):
        raise DeductionUnconfirmed('Missing or invalid ledger configuration')
    async with httpx.AsyncClient(base_url=url, timeout=5, trust_env=False,
                                 follow_redirects=False, transport=transport) as client:
        async def send(payload: dict) -> dict:
            return await deduct_credit(payload, client=client, issuer=issuer)
        yield send


async def deduct_credit(payload: dict, *, client=None, issuer=None) -> dict:
    if client is None or issuer is None or issuer.issuer != 'model-service':
        raise DeductionUnconfirmed('Ledger client is not configured')
    body = _Deduction.model_validate(payload).model_dump(mode='json')
    if not body['amount'].strip('0.'):
        raise ValueError('扣款金额必须为正数')
    identity = UserContext(user_id='model-service', tenant_id=body['tenant_id'], workspace_id='')
    async with asyncio.timeout(6):
        token = await asyncio.to_thread(issuer.issue_internal_token, identity, 'ops-service')
        response = await client.post('/internal/v1/credit/deduct', json=body,
                                     headers={'Authorization': f'Bearer {token}'})
    try:
        envelope = response.json()
        code = envelope['code']
        if type(code) is int and response.status_code == 409 and code == 409:
            raise DeductionConflict('Ledger deduction conflict')
        if response.status_code != 200 or type(code) is not int or code != 0:
            raise DeductionUnconfirmed('Ledger did not confirm deduction')
        return _Receipt.model_validate(envelope['data']).model_dump(mode='json')
    except (ValueError, TypeError, KeyError):
        raise DeductionUnconfirmed('Invalid ledger receipt') from None
