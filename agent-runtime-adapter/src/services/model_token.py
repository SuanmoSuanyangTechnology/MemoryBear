"""Session-scoped HMAC token used by the model facade.

Wire format: ``dshr_<base64url(payload_json)>.<base64url(hmac_sha256)>``.
The payload binds the tenant / user / workspace / runtime session and the
selected ``model_config_id`` so the facade can serve provider calls without any
database lookup and without exposing provider credentials to the engine.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any

TOKEN_PREFIX = "dshr_"
TOKEN_VERSION = 1
_EXPIRY_LEEWAY_S = 60


class InvalidModelToken(Exception):
    """Malformed, tampered, or expired facade token."""


@dataclass(frozen=True)
class ModelTokenClaims:
    tenant_id: str
    user_id: str
    workspace_id: str
    runtime_session_id: str
    model_config_id: str
    exp: int
    # App-scoped bindings (empty for plain workbench sessions). The same token
    # authenticates the model facade and the MCP resource bridge, so the bridge
    # can resolve the app/release the session was created for.
    app_id: str = ""
    app_release_id: str = ""
    external_key: str = ""
    builder: bool = False


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(text + padding)
    except (binascii.Error, ValueError) as exc:
        raise InvalidModelToken("malformed base64url segment") from exc


def _sign(secret: str, payload_b64: str) -> str:
    digest = hmac.new(
        secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256
    ).digest()
    return _b64url_encode(digest)


def issue_model_token(
    secret: str,
    *,
    tenant_id: str,
    user_id: str,
    workspace_id: str,
    runtime_session_id: str,
    model_config_id: str,
    ttl_s: int,
    now_s: int | None = None,
    app_id: str = "",
    app_release_id: str = "",
    external_key: str = "",
    builder: bool = False,
) -> tuple[str, int]:
    """Return ``(token, expires_at_ms)`` for the given binding."""

    issued_at = int(time.time()) if now_s is None else int(now_s)
    expires_at = issued_at + int(ttl_s)
    payload: dict[str, Any] = {
        "v": TOKEN_VERSION,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "workspace_id": workspace_id,
        "runtime_session_id": runtime_session_id,
        "model_config_id": model_config_id,
        "iat": issued_at,
        "exp": expires_at,
    }
    if app_id:
        payload["app_id"] = app_id
    if app_release_id:
        payload["app_release_id"] = app_release_id
    if external_key:
        payload["external_key"] = external_key
    if builder:
        payload["builder"] = True
    payload_b64 = _b64url_encode(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    signature = _sign(secret, payload_b64)
    return f"{TOKEN_PREFIX}{payload_b64}.{signature}", expires_at * 1000


def verify_model_token(
    secret: str, token: str, *, now_s: int | None = None
) -> ModelTokenClaims:
    """Validate the token and return its claims; raise ``InvalidModelToken``."""

    if not token.startswith(TOKEN_PREFIX):
        raise InvalidModelToken("missing token prefix")
    body = token[len(TOKEN_PREFIX) :]
    payload_b64, separator, signature = body.partition(".")
    if not separator or not payload_b64 or not signature:
        raise InvalidModelToken("malformed token")
    expected = _sign(secret, payload_b64)
    if not hmac.compare_digest(expected, signature):
        raise InvalidModelToken("signature mismatch")
    try:
        payload: Any = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidModelToken("malformed payload") from exc
    if not isinstance(payload, dict):
        raise InvalidModelToken("malformed payload")
    if payload.get("v") != TOKEN_VERSION:
        raise InvalidModelToken("unsupported token version")
    expires_at = payload.get("exp")
    if not isinstance(expires_at, int):
        raise InvalidModelToken("missing expiry")
    current = int(time.time()) if now_s is None else int(now_s)
    if current > expires_at + _EXPIRY_LEEWAY_S:
        raise InvalidModelToken("token expired")
    fields = {
        key: payload.get(key)
        for key in (
            "tenant_id",
            "user_id",
            "workspace_id",
            "runtime_session_id",
            "model_config_id",
        )
    }
    if not all(isinstance(value, str) and value for value in fields.values()):
        raise InvalidModelToken("missing identity claims")
    optional = {
        key: payload.get(key) if isinstance(payload.get(key), str) else ""
        for key in ("app_id", "app_release_id", "external_key")
    }
    return ModelTokenClaims(
        exp=expires_at,
        builder=payload.get("builder") is True,
        **fields,
        **optional,
    )


__all__ = [
    "InvalidModelToken",
    "ModelTokenClaims",
    "TOKEN_PREFIX",
    "issue_model_token",
    "verify_model_token",
]
