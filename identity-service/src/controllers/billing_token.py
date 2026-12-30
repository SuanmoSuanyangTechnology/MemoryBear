"""由凭据确定计费调用方向，禁止调用方自选身份、目标或权限。"""

import secrets
from uuid import UUID

from auth_sdk.billing import SUBJECTS, TARGETS, TOKEN_PATH, TOKEN_TTL
from auth_sdk.schema import UserContext
from auth_sdk.token import LocalTokenIssuer
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from src.config import settings
from src.controllers.jwks import key_loader

router = APIRouter()


class BillingTokenRequest(BaseModel, extra="forbid"):
    tenant_id: UUID


@router.post(TOKEN_PATH)
def issue_billing_token(body: BillingTokenRequest, request: Request, response: Response) -> dict:
    model = settings.MODEL_SERVICE_BILLING_CREDENTIAL.strip().encode()
    ops = settings.OPS_SERVICE_BILLING_CREDENTIAL.strip().encode()
    if not model or not ops or secrets.compare_digest(model, ops):
        raise HTTPException(503, "Billing credentials unavailable")
    scheme, _, credential = request.headers.get("authorization", "").partition(" ")
    is_model = secrets.compare_digest(credential.encode(), model)
    is_ops = secrets.compare_digest(credential.encode(), ops)
    if scheme.lower() != "bearer" or not (is_model or is_ops):
        raise HTTPException(401, "Invalid service credential")
    caller = "model-service" if is_model else "ops-service"
    key = key_loader.current_keys()[0]
    issuer = LocalTokenIssuer(key.private_pem, key.kid, ttl=TOKEN_TTL, issuer=caller)
    identity = UserContext(
        user_id=SUBJECTS[caller],
        tenant_id=str(body.tenant_id),
        workspace_id="",
        auth_type="billing_service",
    )
    response.headers["Cache-Control"] = "no-store"
    return {
        "access_token": issuer.issue_internal_token(identity, TARGETS[caller]),
        "expires_in": TOKEN_TTL,
    }
