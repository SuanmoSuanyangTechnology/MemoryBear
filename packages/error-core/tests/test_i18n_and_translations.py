from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from error_core.i18n import normalize_locale, parse_accept_language, resolve_locale
from error_core.translations import (
    TranslationCatalog,
    get_current_locale,
    locale_context,
    reset_current_locale,
    set_current_locale,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("zh", "zh"),
        ("en", "en"),
        ("zh-CN", "zh"),
        ("zh-Hans-CN", "zh"),
        ("EN-us", "en"),
        ("  en-GB  ", "en"),
        ("en-001", "en"),
        ("en-u-ca-gregory", "en"),
        ("en-x-custom", "en"),
        ("fr", None),
        ("ja-JP", None),
        ("en-", None),
        ("en-a", None),
        ("en-12", None),
        ("en-x", None),
        ("en-a-b", None),
        ("en-INVALID!", None),
        ("en-123456789", None),
        ("en_US", None),
        ("", None),
        ("   ", None),
        (None, None),
        (123, None),
    ],
)
def test_normalize_locale(raw: object, expected: str | None) -> None:
    assert normalize_locale(raw) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("*", None),
        ("fr-FR, de;q=0.9", None),
        ("en-US,en;q=0.9,zh-CN;q=0.8", "en"),
        ("zh-CN,zh;q=0.9,en;q=0.8", "zh"),
        ("en;q=0.5, zh;q=0.9", "zh"),
        ("zh;q=0.8, en;q=0.8", "zh"),
        ("en;q=0.8, zh;q=0.8", "en"),
        ("en;q=0, zh;q=0.5", "zh"),
        ("en;q=0.0, zh;q=0.0", None),
        ("en;Q=0.9, zh;q=0.5", "en"),
        ("en; q = 0.7 , zh; q = 0.6", "en"),
        ("en;q=1.000, zh;q=0.5", "en"),
        ("en;q=0.123, zh;q=0.1", "en"),
        ("en;level=1;q=0.7, zh;q=0.5", "en"),
        # Malformed quality weights must not silently default to 1.0 or override valid entries.
        ("en;q=.7, zh;q=0.6", "zh"),
        ("en;q=00.5, zh;q=0.4", "zh"),
        ("en;q=0.1234, zh;q=0.4", "zh"),
        ("en;q=01, zh;q=0.4", "zh"),
        ("en;q=abc, zh;q=0.5", "zh"),
        ("en;q=abc;q=0.9, zh;q=0.5", "zh"),
        ("en;q=-0.5, zh;q=0.5", "zh"),
        ("en;q=1.2.3, zh;q=0.5", "zh"),
        ("en;q=1.5, zh;q=0.5", "zh"),
        ("en;q=NaN, zh;q=0.5", "zh"),
        ("en;q=inf, zh;q=0.5", "zh"),
        ("en;q=, zh;q=0.5", "zh"),
        ("en;q=0.9extra, zh;q=0.5", "zh"),
        ("en;q=0.8;q=0.2, zh;q=0.5", "zh"),
        ("en;q=０.９, zh;q=0.5", "zh"),
        ("en;q=٠.٩, zh;q=0.5", "zh"),
        # Malformed subtags must be rejected instead of truncated to the primary language.
        ("en-a, zh-CN;q=0.5", "zh"),
        ("en-12, zh-CN;q=0.5", "zh"),
        ("en-INVALID!, zh-CN;q=0.5", "zh"),
        ("en-, zh;q=0.2", "zh"),
        ("en-123456789, zh;q=0.2", "zh"),
        ("en;q=bad", None),
    ],
)
def test_parse_accept_language(header: str | None, expected: str | None) -> None:
    assert parse_accept_language(header) == expected


def test_parse_accept_language_handles_non_string() -> None:
    assert parse_accept_language(123) is None  # type: ignore[arg-type]


def test_resolve_locale_precedence_and_fallbacks() -> None:
    assert resolve_locale("en", "zh", "zh-CN", "zh", default="zh") == "en"
    assert resolve_locale("fr", "en-US", "zh-CN", "zh", default="zh") == "en"
    assert resolve_locale(None, "fr", "en;q=0.9, zh;q=0.8", "zh", default="zh") == "en"
    assert resolve_locale(None, None, "fr-FR", "en-GB", default="zh") == "en"
    assert resolve_locale(None, None, None, "fr", default="en-US") == "en"
    assert resolve_locale(None, None, None, None, default="invalid") == "zh"


def test_current_locale_token_and_context_manager_isolation() -> None:
    assert get_current_locale() is None

    tok_outer = set_current_locale("zh")
    try:
        assert get_current_locale() == "zh"
        tok_inner = set_current_locale("en")
        try:
            assert get_current_locale() == "en"
        finally:
            reset_current_locale(tok_inner)
        assert get_current_locale() == "zh"

        with locale_context("en") as active:
            assert active == "en"
            assert get_current_locale() == "en"
            with pytest.raises(RuntimeError, match="boom"):
                with locale_context("zh"):
                    assert get_current_locale() == "zh"
                    raise RuntimeError("boom")
            assert get_current_locale() == "en"

        assert get_current_locale() == "zh"
    finally:
        reset_current_locale(tok_outer)

    assert get_current_locale() is None


def test_current_locale_backwards_compatible_manual_restore() -> None:
    previous = get_current_locale()
    set_current_locale("en")
    assert get_current_locale() == "en"
    set_current_locale(previous)
    assert get_current_locale() is None


def test_locale_context_isolates_concurrent_async_tasks() -> None:
    async def scenario() -> None:
        gate = asyncio.Event()
        entered = 0

        async def worker(locale: str) -> tuple[str | None, str | None]:
            nonlocal entered
            with locale_context(locale):
                first = get_current_locale()
                entered += 1
                if entered == 2:
                    gate.set()
                await asyncio.wait_for(gate.wait(), timeout=1.0)
                second = get_current_locale()
                return first, second

        r1, r2 = await asyncio.gather(worker("en"), worker("zh"))
        assert r1 == ("en", "en")
        assert r2 == ("zh", "zh")
        assert get_current_locale() is None

    asyncio.run(scenario())


def _write_catalogs(directory: Path, zh: object, en: object) -> None:
    (directory / "zh.json").write_text(json.dumps(zh, ensure_ascii=False), encoding="utf-8")
    (directory / "en.json").write_text(json.dumps(en, ensure_ascii=False), encoding="utf-8")


def test_translation_catalog_load_translate_and_immutability(tmp_path: Path) -> None:
    _write_catalogs(
        tmp_path,
        zh={
            "errors": {
                "greeting": "你好 {name}",
                "only_zh": "仅中文",
            }
        },
        en={
            "errors": {
                "greeting": "Hello {name}",
            }
        },
    )

    catalog = TranslationCatalog("dummy", label="test service")
    loaded = catalog.load_catalogs(tmp_path)
    catalog._catalogs = loaded

    assert catalog.default_locale == "zh"
    assert catalog.translate("errors.greeting", "en-US", name="Alice") == "Hello Alice"
    assert catalog.translate("errors.greeting", "zh-CN", name="Alice") == "你好 Alice"
    # Key missing in en falls back to default locale (zh).
    assert catalog.translate("errors.only_zh", "en") == "仅中文"
    # Built-in BizCode namespace is injected automatically.
    assert catalog.translate("codes.OK", "en") == "Success"
    assert catalog.translate("codes.OK", "zh") == "成功"
    # Unknown keys and single-segment/non-string keys return the key unchanged.
    assert catalog.translate("errors.missing", "en") == "errors.missing"
    assert catalog.translate("errors", "en") == "errors"
    # Bad format parameters return the unformatted template rather than crashing.
    assert catalog.translate("errors.greeting", "en", wrong="Alice") == "Hello {name}"

    # Configure switches default locale; unsupported values keep current default.
    catalog.configure("en-GB")
    assert catalog.default_locale == "en"
    assert catalog.translate("errors.greeting", name="Bob") == "Hello Bob"
    assert catalog.resolve_locale() == "en"
    catalog.configure("fr-FR")
    assert catalog.default_locale == "en"

    # Loaded catalogs and nested namespaces must be immutable.
    with pytest.raises(TypeError):
        loaded["en"]["errors"] = {}  # type: ignore[index]
    with pytest.raises(TypeError):
        loaded["en"]["errors"]["greeting"] = "tampered"  # type: ignore[index]
    with pytest.raises(TypeError):
        loaded["en"]["codes"]["OK"] = "tampered"  # type: ignore[index]


@pytest.mark.parametrize(
    "bad_zh",
    [
        {},
        {"errors": {}},
        {"errors": {"bad_val": 123}},
        {"codes": {"OK": "conflict"}},
        ["not-a-dict"],
    ],
)
def test_translation_catalog_rejects_invalid_resources(
    tmp_path: Path, bad_zh: object
) -> None:
    _write_catalogs(tmp_path, zh=bad_zh, en={"errors": {"ok": "ok"}})
    catalog = TranslationCatalog("dummy", label="test service")
    with pytest.raises(ValueError, match="Invalid test service translation resources"):
        catalog.load_catalogs(tmp_path)


def test_translation_catalog_missing_directory_raises(tmp_path: Path) -> None:
    catalog = TranslationCatalog("dummy", label="missing")
    with pytest.raises(ValueError, match="Invalid missing translation resources"):
        catalog.load_catalogs(tmp_path / "does-not-exist")
