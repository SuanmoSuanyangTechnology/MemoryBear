"""Credential redaction shared by log filters, formatters and failure logs."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote_plus

_URL_CREDENTIAL = re.compile(r"(://)[^\s/?#@]+@")
_QUERY_PARAMETER = re.compile(r"([?&])([^?&#=\s]+)=([^&#\s\"'<>\\]*)")
_CREDENTIAL_SUFFIX = re.compile(
    r"_(?:key|token|secret|password|passwd|auth|authorization|signature|credential|credentials|cookie)$"
)
_SECRET_VALUE = re.compile(
    r"""(?ix)
    (\b[a-z0-9_-]*(?:password|passwd|secret|token|api[_-]?key|authorization|cookie)[a-z0-9_-]*\b)
    (["']?\s*(?:[=:]|\bis\b)\s*)
    ("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?:Bearer|Basic)\s+[^\s,;"']+|[^\s,;&"'\\]+)
    """
)
_ASSIGNED_CREDENTIAL = re.compile(
    r"""(?ix)
    (\b[a-z0-9_-]*(?:signature|credential)[a-z0-9_-]*\b)
    (["']?\s*[=:]\s*)
    ("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;&"'\\]+)
    """
)
_BEARER_VALUE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_CREDENTIAL_FIELDS = frozenset(
    {
        "auth",
        "password",
        "passwd",
        "secret",
        "secret_key",
        "api_key",
        "apikey",
        "key",
        "authorization",
        "token",
        "access_token",
        "refresh_token",
        "session_token",
        "cookie",
        "signature",
        "sig",
        "credential",
        "credentials",
        "x_amz_signature",
        "x_amz_credential",
        "x_goog_signature",
        "x_goog_credential",
    }
)
_COMPOUND_CREDENTIAL_TERMS = frozenset(
    {
        "auth",
        "authorization",
        "password",
        "passwd",
        "passwords",
        "secret",
        "secrets",
        "token",
        "cookie",
        "cookies",
        "signature",
        "signatures",
        "credential",
        "credentials",
        "apikey",
    }
)
# Plural "tokens" commonly names LLM usage counters (max_tokens, prompt_tokens,
# completion_tokens), so require an explicit credential qualifier alongside it.
_TOKEN_CREDENTIAL_QUALIFIERS = frozenset(
    {
        "auth",
        "authentication",
        "authorization",
        "access",
        "refresh",
        "session",
        "api",
        "oauth",
        "bearer",
        "csrf",
        "xsrf",
        "id",
        "jwt",
        "secret",
        "signing",
        "encryption",
        "recovery",
        "reset",
        "verification",
    }
)
# Precedence: _NON_SECRET_SUFFIXES wins over compound-term matching below so
# metadata and usage counters (e.g. token_count, token_usage, token_limit) stay
# unredacted unless they match _CREDENTIAL_FIELDS or _CREDENTIAL_SUFFIX.
_NON_SECRET_SUFFIXES = frozenset(
    {
        "id",
        "ids",
        "name",
        "names",
        "type",
        "types",
        "kind",
        "mode",
        "scheme",
        "method",
        "algorithm",
        "alg",
        "format",
        "status",
        "state",
        "count",
        "counts",
        "usage",
        "used",
        "remaining",
        "limit",
        "limits",
        "budget",
        "quota",
        "rate",
        "total",
        "sum",
        "length",
        "size",
        "ttl",
        "expires",
        "expiry",
        "expired",
        "expiration",
        "created",
        "updated",
        "at",
        "ms",
        "sec",
        "seconds",
        "enabled",
        "disabled",
        "valid",
        "verified",
        "required",
        "present",
        "missing",
        "configured",
        "source",
        "provider",
        "scope",
        "scopes",
        "prefix",
        "hint",
        "label",
        "version",
        "arn",
        "path",
        "dir",
        "file",
        "index",
        "idx",
    }
)


def _is_credential_field(key: str) -> bool:
    normalized = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", unquote_plus(key))
    normalized = re.sub(r"[^a-z0-9]+", "_", normalized.lower()).strip("_")
    if normalized in _CREDENTIAL_FIELDS or _CREDENTIAL_SUFFIX.search(normalized) is not None:
        return True
    tokens = [token for token in normalized.split("_") if token]
    if not tokens or tokens[-1] in _NON_SECRET_SUFFIXES:
        return False
    if any(token in _COMPOUND_CREDENTIAL_TERMS for token in tokens):
        return True
    if "tokens" in tokens and any(token in _TOKEN_CREDENTIAL_QUALIFIERS for token in tokens):
        return True
    return ("api", "key") in zip(tokens, tokens[1:], strict=False)


def redact_for_log(value: object) -> str:
    text = str(value)
    text = _URL_CREDENTIAL.sub(r"\1***@", text)
    text = _QUERY_PARAMETER.sub(
        lambda match: f"{match[1]}{match[2]}=***" if _is_credential_field(match[2]) else match[0],
        text,
    )

    def replace(match: re.Match[str]) -> str:
        # Query parameters were already classified by key name; do not let the
        # legacy substring rule shadow a non-credential parameter.
        if (
            match.start()
            and match.string[match.start() - 1] in "?&"
            and not _is_credential_field(match.group(1))
        ):
            return match[0]
        value = match.group(3)
        masked = value[0] + "***" + value[0] if value[0] in "\"'" else "***"
        return match.group(1) + match.group(2) + masked

    text = _SECRET_VALUE.sub(replace, text)
    text = _ASSIGNED_CREDENTIAL.sub(
        lambda match: replace(match) if _is_credential_field(match[1]) else match[0],
        text,
    )
    return _BEARER_VALUE.sub(r"\1 ***", text)


def _is_sensitive_argument_key(key: str) -> bool:
    lowered = key.lower()
    return _is_credential_field(key) or any(
        marker in lowered for marker in ("password", "secret", "token", "key")
    )


def redact_extra_value(value: Any, *, _seen: set[int] | None = None) -> Any:
    """Recursively redact structured extra values while preserving JSON primitives."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (Mapping, list, tuple)):
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            return "<circular>"
        seen.add(obj_id)
        try:
            if isinstance(value, Mapping):
                return {
                    key: "***"
                    if _is_credential_field(str(key))
                    else redact_extra_value(item, _seen=seen)
                    for key, item in value.items()
                }
            if isinstance(value, list):
                return [redact_extra_value(item, _seen=seen) for item in value]
            return tuple(redact_extra_value(item, _seen=seen) for item in value)
        finally:
            seen.discard(obj_id)
    return redact_for_log(value)


def redact_extra_field(key: str, value: Any) -> Any:
    """Redact one structured extra field by credential key name first, then value."""
    if _is_credential_field(key):
        return "***"
    return redact_extra_value(value)


def redact_argument(value: Any, *, _seen: set[int] | None = None) -> Any:
    if isinstance(value, (Mapping, list, tuple)):
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            return "<circular>"
        seen.add(obj_id)
        try:
            if isinstance(value, Mapping):
                return {
                    key: "***"
                    if _is_sensitive_argument_key(str(key))
                    else redact_argument(item, _seen=seen)
                    for key, item in value.items()
                }
            if isinstance(value, tuple):
                return tuple(redact_argument(item, _seen=seen) for item in value)
            return [redact_argument(item, _seen=seen) for item in value]
        finally:
            seen.discard(obj_id)
    if isinstance(value, str):
        return redact_for_log(value)
    return value
