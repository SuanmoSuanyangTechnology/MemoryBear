from __future__ import annotations

from uuid import uuid4

import pytest

from error_core.codes import (
    BizCode,
    as_biz_code,
    code_name,
    coerce_code,
    http_status_for,
    is_known_code,
)
from error_core.diagnostics import (
    DiagnosticEntry,
    format_channel_diagnostics,
    format_diagnostics,
    redact,
    truncate_utf8,
)
from error_core.envelope import error_frame, fail, now_ms, success
from error_core.knowledge import knowledge_message, validation_diagnostic
from error_core.messages import code_catalog, fallback_message, load_catalogs, user_message
from error_core.supplier import AggregatedFailure, ChannelFailure, aggregate_channel_failures


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (BizCode.OK, 0),
        (BizCode.UNAUTHORIZED, 2001),
        (4001, 4001),
        (99999, 99999),
        (" 4001 ", 4001),
        ("TOKEN_EXPIRED", 2003),
        ("RATE_LIMIT_EXCEEDED", 3019),
        ("INTERNAL_ERROR", 10001),
        (True, None),
        (False, None),
        (None, None),
        ("", None),
        ("-100", None),
        ("UNKNOWN_CODE", None),
        # Non-ASCII digits / superscripts must not raise ValueError or coerce to ASCII ints.
        ("²", None),
        ("²³", None),
        ("٠", None),
        ("１０００", None),
    ],
)
def test_coerce_code(raw: object, expected: int | None) -> None:
    assert coerce_code(raw) == expected  # type: ignore[arg-type]


def test_code_helpers_and_legacy_http_mapping() -> None:
    assert is_known_code(BizCode.FORBIDDEN) is True
    assert is_known_code("4001") is True
    assert is_known_code("TOKEN_INVALID") is True
    assert is_known_code(99999) is False
    assert is_known_code("²") is False

    assert as_biz_code("TOKEN_EXPIRED") is BizCode.TOKEN_EXPIRED
    assert as_biz_code(99999) is BizCode.BAD_REQUEST
    assert as_biz_code("²") is BizCode.BAD_REQUEST
    assert as_biz_code(None) is BizCode.BAD_REQUEST

    # Wire-frozen legacy statuses.
    assert http_status_for(BizCode.LOGIN_FAILED) == 200
    assert http_status_for(BizCode.USER_NOT_FOUND) == 200
    assert http_status_for(BizCode.NOT_FOUND) == 400
    assert http_status_for(BizCode.ACL_RULE_NOT_FOUND) == 404
    assert http_status_for(BizCode.INTERNAL_ERROR) == 500
    assert http_status_for(9999) == 400
    assert http_status_for(12345) == 500
    assert http_status_for(None) == 400

    assert code_name(BizCode.OK) == "OK"
    assert code_name(99999) == "99999"
    assert code_name("CUSTOM") == "CUSTOM"
    assert code_name(None) == "UNKNOWN"


def test_builtin_catalogs_cover_every_biz_code() -> None:
    catalogs = load_catalogs()
    assert set(catalogs) == {"zh", "en"}
    for member in BizCode:
        assert member.name in catalogs["zh"], f"missing zh message for {member.name}"
        assert member.name in catalogs["en"], f"missing en message for {member.name}"
        assert catalogs["zh"][member.name]
        assert catalogs["en"][member.name]


def test_messages_normalize_regional_locales_and_handle_errors() -> None:
    assert code_catalog("en-US")["OK"] == "Success"
    assert code_catalog("zh-CN")["OK"] == "成功"
    assert code_catalog("fr")["OK"] == "成功"

    assert user_message(BizCode.OK, "en-US") == "Success"
    assert user_message(BizCode.OK, "EN") == "Success"
    assert user_message(BizCode.OK, "zh-Hans-CN") == "成功"
    assert user_message(BizCode.OK, None) == "成功"
    # Positional-only code/locale allows context dicts containing 'code' or 'locale' keys.
    assert user_message(BizCode.OK, "en", code="ignored", locale="ignored") == "Success"
    assert user_message(99999, "en") is None
    assert user_message("²", "en") is None

    assert "temporarily unavailable" in fallback_message(503, "en-US")
    assert "服务暂时不可用" in fallback_message(500, "zh-CN")
    assert "Request failed" in fallback_message(400, "en-GB")
    assert "请求处理失败" in fallback_message(400, "fr")


def test_envelope_builders() -> None:
    ts = now_ms()
    assert isinstance(ts, int) and ts > 0

    ok_en = success(locale="en-US")
    assert ok_en["code"] == 0
    assert ok_en["msg"] == "Success"
    assert ok_en["data"] == {}
    assert ok_en["error"] == ""
    assert isinstance(ok_en["time"], int)

    # Falsy non-None data values and explicit empty msg must be preserved.
    assert success(data=[], msg="")["data"] == []
    assert success(data=[], msg="")["msg"] == ""
    assert success(data=0)["data"] == 0
    assert success(data=False)["data"] is False

    err = fail(BizCode.BAD_REQUEST.value, "bad", error="trace_id=abc", data={"k": "v"})
    assert err["code"] == 1000
    assert err["msg"] == "bad"
    assert err["error"] == "trace_id=abc"
    assert err["data"] == {"k": "v"}

    frame = error_frame(
        code=BizCode.RATE_LIMITED.value,
        msg="slow down",
        error="upstream_status=429",
        retryable=True,
        attempts=2,
        channel_id="ch-1",
    )
    assert "retry_after_seconds" not in frame
    assert frame["retryable"] is True
    assert frame["attempts"] == 2
    assert frame["channel_id"] == "ch-1"

    frame_with_retry = error_frame(
        code=BizCode.RATE_LIMITED.value,
        msg="slow down",
        error="upstream_status=429",
        retryable=True,
        retry_after_seconds=30,
    )
    assert frame_with_retry["retry_after_seconds"] == 30


def test_diagnostics_truncate_utf8_and_redaction() -> None:
    assert truncate_utf8("hello", 10) == "hello"
    assert truncate_utf8("hello", 0) == ""
    assert truncate_utf8("hello world", -5) == ""

    # Multi-byte CJK (3 bytes each) and emoji (4 bytes each) never split code points.
    cjk = "你好世界测试"
    truncated = truncate_utf8(cjk, 10)
    assert len(truncated.encode("utf-8")) <= 10
    assert truncated.endswith("…")

    emoji = "😀😃😄😁"
    truncated_emoji = truncate_utf8(emoji, 6)
    assert len(truncated_emoji.encode("utf-8")) <= 6
    assert truncated_emoji == "…"

    # Tiny budget smaller than marker returns truncated prefix without marker.
    assert truncate_utf8("abcdef", 2, marker="...") == "ab"

    # Credential redaction vs safe plain-English phrases and token counters.
    raw = (
        'Authorization: Bearer secret-abc-123; api_key="sk-test-999"; '
        "token=tok_xyz; Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig_val; "
        "missing bearer token; max_tokens=4096"
    )
    cleaned = redact(raw)
    assert "secret-abc-123" not in cleaned
    assert "sk-test-999" not in cleaned
    assert "tok_xyz" not in cleaned
    assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
    assert "missing bearer token" in cleaned
    assert "max_tokens=4096" in cleaned

    rendered = format_diagnostics(
        provider="acme",
        upstream_status=401,
        upstream_code="invalid_api_key",
        channel="primary",
        attempts=2,
        trace_id="trace-1",
        detail='api_key="sk-secret" quote="ok" \\path',
    )
    assert "provider=acme" in rendered
    assert "upstream_status=401" in rendered
    assert "upstream_code=invalid_api_key" in rendered
    assert "channel=primary" in rendered
    assert "attempts=2" in rendered
    assert "trace_id=trace-1" in rendered
    assert "sk-secret" not in rendered
    assert r"\"ok\"" in rendered
    assert r"\\path" in rendered

    # Total budget enforced for oversized detail.
    huge = format_diagnostics(detail="中" * 5000)
    assert len(huge.encode("utf-8")) <= 8192


def test_format_channel_diagnostics_deduplicates_and_caps_entries() -> None:
    entries = [
        DiagnosticEntry(provider=f"p{i}", upstream_status=503, detail=f"err-{i}")
        for i in range(7)
    ]
    entries.insert(1, entries[0])  # duplicate
    result = format_channel_diagnostics(
        entries, trace_id="tr-99", detail="token=secret-value"
    )
    assert "p0" in result
    assert "p4" in result
    assert "p5" not in result
    assert "... (+2 more)" in result
    assert "trace_id=tr-99" in result
    assert "secret-value" not in result


def test_knowledge_helpers() -> None:
    assert (
        knowledge_message(BizCode.KB_FILE_DUPLICATE.value, "en-US")
        == "The knowledge base already contains an identical file."
    )
    assert (
        knowledge_message(BizCode.KB_FILE_DUPLICATE.value, None)
        == "检测到库中已存在相同文件"
    )
    assert knowledge_message(99999, "en", legacy_message="legacy copy") == "legacy copy"
    assert knowledge_message(99999, "en") != ""

    diag = validation_diagnostic(
        [
            {"loc": ("body", "api_key"), "msg": "leaked sk-123", "type": "value_error"},
            {"loc": ("body", "title"), "msg": "too short", "type": "string_too_short"},
        ]
    )
    assert "sk-123" not in diag
    assert "body.api_key:" in diag
    assert "sensitive field (value_error)" in diag
    assert "body.title: too short (string_too_short)" in diag


def test_aggregate_channel_failures() -> None:
    def _failure(
        biz_code: int | None, *, retryable: bool, silent: bool = False
    ) -> ChannelFailure:
        return ChannelFailure(
            channel_id=uuid4(),
            provider="acme",
            error_type="http",
            biz_code=biz_code,
            http_status=503,
            upstream_code=None,
            message="failed",
            retryable=retryable,
            silent=silent,
        )

    assert aggregate_channel_failures([]) is None
    assert aggregate_channel_failures([_failure(None, retryable=True)]) == AggregatedFailure(
        biz_code=int(BizCode.NO_AVAILABLE_CHANNEL), retryable=False, silent=False
    )
    assert aggregate_channel_failures(
        [_failure(BizCode.LLM_ERROR.value, retryable=True, silent=True)]
    ) == AggregatedFailure(biz_code=int(BizCode.LLM_ERROR), retryable=True, silent=True)
    # Identical codes preserve the shared code and AND retryable/silent.
    assert aggregate_channel_failures(
        [
            _failure(BizCode.API_KEY_INVALID.value, retryable=False, silent=True),
            _failure(BizCode.API_KEY_INVALID.value, retryable=False, silent=False),
        ]
    ) == AggregatedFailure(biz_code=int(BizCode.API_KEY_INVALID), retryable=False, silent=False)
    # All transient: RATE_LIMITED wins when present, else SERVICE_UNAVAILABLE.
    assert aggregate_channel_failures(
        [
            _failure(BizCode.SERVICE_UNAVAILABLE.value, retryable=True),
            _failure(BizCode.RATE_LIMITED.value, retryable=True),
        ]
    ) == AggregatedFailure(biz_code=int(BizCode.RATE_LIMITED), retryable=True, silent=False)
    assert aggregate_channel_failures(
        [
            _failure(BizCode.INTERNAL_ERROR.value, retryable=True),
            _failure(BizCode.UPSTREAM_UNKNOWN.value, retryable=True),
        ]
    ) == AggregatedFailure(
        biz_code=int(BizCode.SERVICE_UNAVAILABLE), retryable=True, silent=False
    )
    # Mixed transient + non-transient collapses to NO_AVAILABLE_CHANNEL.
    assert aggregate_channel_failures(
        [
            _failure(BizCode.SERVICE_UNAVAILABLE.value, retryable=True),
            _failure(BizCode.API_KEY_INVALID.value, retryable=False),
        ]
    ) == AggregatedFailure(
        biz_code=int(BizCode.NO_AVAILABLE_CHANNEL), retryable=False, silent=False
    )
