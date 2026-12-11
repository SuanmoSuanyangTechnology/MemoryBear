"""MCP Streamable-HTTP endpoint for the resource bridge.

Bypasses the internal-header auth middleware: callers authenticate with the
session-scoped ``dshr_`` bearer token, exactly like the model facade.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ...services.model_token import (
    InvalidModelToken,
    ModelTokenClaims,
    verify_model_token,
)
from ..dependencies import RuntimeDep

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent-runtime", tags=["Agent Runtime MCP Bridge"])


def _resolve_claims(request: Request, runtime: RuntimeDep) -> ModelTokenClaims:
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        raise InvalidModelToken("missing bearer token")
    token = authorization[len("Bearer ") :].strip()
    secret = runtime.settings.agent_runtime_model_token_secret.get_secret_value()
    return verify_model_token(secret, token)


@router.post("/mcp")
async def mcp_post(request: Request, runtime: RuntimeDep) -> Response:
    try:
        claims = _resolve_claims(request, runtime)
    except InvalidModelToken as exc:
        return JSONResponse(status_code=401, content={"error": str(exc)})
    try:
        payload: Any = await request.json()
    except ValueError:
        return JSONResponse(
            status_code=400,
            content={
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            },
        )
    status, body = await runtime.mcp_bridge.handle(claims, payload)
    if body is None:
        return Response(status_code=status)
    return JSONResponse(status_code=status, content=body)


@router.get("/mcp")
async def mcp_get() -> Response:
    # No server-initiated SSE stream; the spec allows answering 405 here.
    return JSONResponse(
        status_code=405,
        headers={"Allow": "POST, DELETE"},
        content={"error": "server-initiated SSE is not supported"},
    )


@router.delete("/mcp")
async def mcp_delete() -> Response:
    return Response(status_code=200)


__all__ = ["router"]
