"""M6: shared worker HTTP pool and model-service signing identity, no client retries."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Literal
from uuid import UUID

import httpx
from auth_sdk.schema import UserContext
from auth_sdk.token import LocalTokenIssuer
from pydantic import BaseModel, Field, StrictBool, StrictInt


class LedgerConfigError(ValueError):
    """Configuration must be fixed before claiming settlement work."""


class InvalidReceipt(ValueError):
    """A purported success cannot be reconciled; never infer that no debit occurred."""


class DeductionConflict(RuntimeError):
    """Only an explicit ledger conflict stops automatic replay."""


class DeductionUnconfirmed(RuntimeError):
    """Keep the detail pending and let the worker replay the same identifiers."""


class CreditAdmission(BaseModel):
    allowed: StrictBool
    balance: Decimal | None = Field(default=None, allow_inf_nan=False)
    reason: Literal['CREDIT_INSUFFICIENT'] | None
    ledger_mode: Literal['local']
    cutover_version: StrictInt = Field(gt=0, le=2**63 - 1)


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


def _validate_config(origin, issuer):
    try:
        url = httpx.URL(origin)
    except (TypeError, ValueError, httpx.InvalidURL):
        raise LedgerConfigError('Invalid ledger origin') from None
    # Only literal loopback addresses can use plaintext; never rely on DNS for this exception.
    loopback = url.scheme == 'http' and url.host in ('127.0.0.1', '::1')
    if (not url.host or (url.scheme != 'https' and not loopback) or url.userinfo or url.query
            or url.fragment or url.path != '/' or getattr(issuer, 'issuer', None) != 'model-service'
            or not getattr(issuer, 'private_key', None) or not getattr(issuer, 'kid', None)
            or not callable(getattr(issuer, 'issue_internal_token', None))):
        raise LedgerConfigError('Missing or invalid ledger configuration')
    return url


def credit_http_client(
    base_url: str, issuer: LocalTokenIssuer, *, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    url = _validate_config(base_url, issuer)
    return httpx.AsyncClient(
        base_url=url, timeout=5, trust_env=False, follow_redirects=False, transport=transport
    )


async def check_admission(
    tenant_id: UUID, *, client: httpx.AsyncClient, issuer: LocalTokenIssuer
) -> CreditAdmission:
    _validate_config(client.base_url, issuer)
    identity = UserContext(user_id='model-service', tenant_id=str(tenant_id), workspace_id='')
    async with asyncio.timeout(6):
        token = await asyncio.to_thread(issuer.issue_internal_token, identity, 'ops-service')
        if not token:
            raise LedgerConfigError('Missing ledger identity')
        response = await client.post(
            '/internal/v1/credit/admission-check', json={'tenant_id': str(tenant_id)},
            follow_redirects=False, headers={'Authorization': f'Bearer {token}'},
        )
    if response.status_code != 200:
        raise ValueError('Ledger did not confirm admission')
    # Decode JSON numbers directly, without rounding across the admission thresholds.
    envelope = response.json(parse_float=Decimal)
    code = envelope['code']
    if type(code) is not int or code != 0:
        raise ValueError('Ledger did not confirm admission')
    decision = CreditAdmission.model_validate(envelope['data'])
    if decision.allowed != (decision.reason is None):
        raise ValueError('Inconsistent ledger admission')
    return decision


@asynccontextmanager
async def billing_client(base_url: str, issuer: LocalTokenIssuer, *, transport=None):
    """Host supplies a trusted ops origin and dedicated issuer at worker startup."""
    url = _validate_config(base_url, issuer)
    async with httpx.AsyncClient(base_url=url, timeout=5, trust_env=False,
                                 follow_redirects=False, transport=transport) as client:
        async def send(payload: dict) -> dict:
            return await deduct_credit(payload, client=client, issuer=issuer)
        yield send


async def deduct_credit(payload: dict, *, client=None, issuer=None) -> dict:
    _validate_config(getattr(client, 'base_url', None), issuer)
    body = _Deduction.model_validate(payload).model_dump(mode='json')
    if not body['amount'].strip('0.'):
        raise ValueError('扣款金额必须为正数')
    identity = UserContext(user_id='model-service', tenant_id=body['tenant_id'], workspace_id='')
    try:
        async with asyncio.timeout(6):
            token = await asyncio.to_thread(issuer.issue_internal_token, identity, 'ops-service')
            if not token:
                raise LedgerConfigError('Missing ledger identity')
            response = await client.post('/internal/v1/credit/deduct', json=body,
                                         follow_redirects=False, headers={'Authorization': f'Bearer {token}'})
    except (TimeoutError, httpx.TransportError) as exc:
        raise DeductionUnconfirmed('Ledger transport failed') from exc
    if response.is_redirect or response.status_code in (401, 403):
        raise LedgerConfigError('Ledger rejected service identity or origin')
    if response.status_code not in (200, 409):
        raise DeductionUnconfirmed('Ledger did not confirm deduction')
    try:
        envelope = response.json()
        code = envelope['code']
        if type(code) is int and response.status_code == 409 and code == 409:
            raise DeductionConflict('Ledger deduction conflict')
        if response.status_code != 200 or type(code) is not int or code != 0:
            raise DeductionUnconfirmed('Ledger did not confirm deduction')
        return _Receipt.model_validate(envelope['data']).model_dump(mode='json')
    except (ValueError, TypeError, KeyError):
        raise InvalidReceipt('Invalid ledger receipt') from None
