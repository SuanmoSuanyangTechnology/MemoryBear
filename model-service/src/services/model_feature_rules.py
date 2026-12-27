"""Capability feature normalization shared by catalog sync, overrides and profiles."""

from __future__ import annotations

from collections.abc import Iterable

from ..errors import BizCode, BusinessException

SUPPORTED_FEATURES = ("thinking", "thinking_only", "json_output", "function_call")


def normalize_features(values: Iterable[object] | None) -> list[str]:
    """Validate supported feature names and keep thinking/thinking_only exclusive."""
    result: list[str] = []
    for value in values or ():
        text = str(value).strip()
        if not text or text in result:
            continue
        if text not in SUPPORTED_FEATURES:
            raise BusinessException(f"不支持的能力特征: {text}", BizCode.INVALID_PARAMETER)
        result.append(text)
    if "thinking_only" in result:
        result = [item for item in result if item not in {"thinking", "json_output"}]
    return result
