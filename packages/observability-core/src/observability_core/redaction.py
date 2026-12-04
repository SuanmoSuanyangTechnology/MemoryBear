"""Credential redaction shared by log filters, formatters and failure logs."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote_plus

_URL_CREDENTIAL = re.compile(r"(://)[^\s/?#@]+@")
_QUERY_PARAMETER = re.compile(r"([?&])([^?&#=\s]+)=([^&#\s\"'<>\\]*)")
_CREDENTIAL_SUFFIX = re.compile(r"_(?:key|token|secret|password|auth|signature|credential)$")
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
        "x_amz_signature",
        "x_amz_credential",
        "x_goog_signature",
        "x_goog_credential",
    }
)


def _is_credential_field(key: str) -> bool:
    normalized = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", unquote_plus(key))
    normalized = normalized.lower().replace("-", "_")
    return normalized in _CREDENTIAL_FIELDS or _CREDENTIAL_SUFFIX.search(normalized) is not None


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


def redact_argument(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "***"
            if any(marker in str(key).lower() for marker in ("password", "secret", "token", "key"))
            else redact_argument(item)
            for key, item in value.items()
        }
    if isinstance(value, tuple):
        return tuple(redact_argument(item) for item in value)
    if isinstance(value, list):
        return [redact_argument(item) for item in value]
    if isinstance(value, str):
        return redact_for_log(value)
    return value
