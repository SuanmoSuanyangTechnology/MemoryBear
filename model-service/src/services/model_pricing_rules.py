"""Pure pricing rules for model supply.

Cost values come from SpeedBear as decimal strings. Sale prices are computed
or validated here before they are persisted on immutable price versions.
"""

from __future__ import annotations

from copy import deepcopy
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any

from ..errors import BizCode, BusinessException

PRICE_META_KEYS = frozenset({"currency", "billing_type", "unit", "model_id", "name", "description"})
TIER_META_KEYS = frozenset({"max_tokens", "min_tokens", "tier", "name"})
NON_PRICE_KEYS = PRICE_META_KEYS | TIER_META_KEYS | frozenset({"tiers", "variants", "time_windows"})
OMNI_INPUT_KEYS = ("omni_text_input", "omni_audio_input", "omni_image_video_input")
OMNI_OUTPUT_KEYS = ("omni_text_only_output", "omni_multimodal_output", "omni_audio_output")
OMNI_KEYS = OMNI_INPUT_KEYS + OMNI_OUTPUT_KEYS


def _invalid(message: str) -> BusinessException:
    return BusinessException(message, BizCode.INVALID_PARAMETER)


def parse_decimal(value: Any, field_name: str, *, allow_zero: bool = True) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise _invalid(f"{field_name} 必须是数字")
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise _invalid(f"{field_name} 必须是数字") from exc
    if not parsed.is_finite():
        raise _invalid(f"{field_name} 必须是有限数字")
    if parsed < 0 or (not allow_zero and parsed == 0):
        comparator = "大于 0" if not allow_zero else "大于或等于 0"
        raise _invalid(f"{field_name} 必须{comparator}")
    return parsed


def format_decimal(value: Decimal, *, min_places: int = 6, max_places: int = 12) -> str:
    with localcontext() as ctx:
        ctx.prec = 32
        rounded = value.quantize(Decimal(1).scaleb(-max_places), rounding=ROUND_HALF_UP)
    if rounded == 0:
        rounded = Decimal(0)
    text = format(rounded, "f")
    if "." not in text:
        return text + ("." + "0" * min_places if min_places else "")
    whole, fraction = text.split(".", 1)
    fraction = fraction[:max_places].rstrip("0")
    if len(fraction) < min_places:
        fraction = fraction.ljust(min_places, "0")
    return f"{whole}.{fraction}" if fraction else whole


def _is_price_scalar(key: str, value: Any) -> bool:
    if key in NON_PRICE_KEYS:
        return False
    return isinstance(value, (str, int, float, Decimal)) and not isinstance(value, bool)


def price_dimensions(pricing: dict[str, Any] | None) -> list[str]:
    if not isinstance(pricing, dict):
        return []
    dimensions: list[str] = []
    for key, value in pricing.items():
        if _is_price_scalar(key, value):
            dimensions.append(key)
        elif key == "tiers" and isinstance(value, list):
            for tier in value:
                if not isinstance(tier, dict):
                    continue
                for tier_key, tier_value in tier.items():
                    if _is_price_scalar(tier_key, tier_value) and tier_key not in dimensions:
                        dimensions.append(tier_key)
    return dimensions


def _scale_value(value: Any, multiplier: Decimal, field_name: str) -> str:
    parsed = parse_decimal(value, field_name)
    with localcontext() as ctx:
        ctx.prec = 32
        return format_decimal(parsed * multiplier)


def scale_price_payload(pricing: dict[str, Any], multiplier: Decimal) -> dict[str, Any]:
    result = deepcopy(pricing)
    for key, value in list(result.items()):
        if _is_price_scalar(key, value):
            result[key] = _scale_value(value, multiplier, key)
        elif key == "tiers" and isinstance(value, list):
            scaled_tiers: list[Any] = []
            for index, tier in enumerate(value):
                if not isinstance(tier, dict):
                    raise _invalid(f"pricing.tiers[{index}] 必须是对象")
                item = deepcopy(tier)
                for tier_key, tier_value in list(item.items()):
                    if _is_price_scalar(tier_key, tier_value):
                        item[tier_key] = _scale_value(
                            tier_value, multiplier, f"tiers[{index}].{tier_key}"
                        )
                scaled_tiers.append(item)
            result[key] = scaled_tiers
    return result


def _billing_kind(cost_prices: dict[str, Any] | None, billing_type: str | None) -> str:
    raw = billing_type or (cost_prices or {}).get("billing_type")
    kind = str(raw or "").strip().lower()
    if not kind:
        raise _invalid("模型缺少计费类型，无法定价")
    if kind not in _ALLOWED_UNIT_KINDS:
        raise _invalid("计费类型不受支持")
    return kind


def _cost_tiers(cost_prices: dict[str, Any], kind: str) -> list[Any] | None:
    if kind != "usage":
        return None
    tiers = cost_prices.get("tiers")
    if isinstance(tiers, list) and tiers:
        return tiers
    return None


def _has_cache_read(cost_prices: dict[str, Any], kind: str) -> bool:
    if kind != "usage":
        return False
    tiers = _cost_tiers(cost_prices, kind)
    if tiers:
        return all(
            isinstance(tier, dict)
            and _is_price_scalar("cache_read", tier.get("cache_read"))
            for tier in tiers
        )
    return _is_price_scalar("cache_read", cost_prices.get("cache_read"))


def _billable_dimensions(cost_prices: dict[str, Any], kind: str) -> tuple[str, ...]:
    if kind == "usage":
        dims = ["input", "output"]
        if _has_cache_read(cost_prices, kind):
            dims.append("cache_read")
        return tuple(dims)
    if kind == "omni":
        return OMNI_KEYS
    if kind in {"embedding", "rerank"}:
        return ("input",)
    if kind == "per_call":
        return ("per_call",)
    if kind == "asr":
        return ("audio_input",)
    return ("input",)


def sale_price_schema(
    cost_prices: dict[str, Any] | None, billing_type: str | None
) -> dict[str, Any]:
    if not isinstance(cost_prices, dict) or not cost_prices:
        raise _invalid("模型缺少有效成本价，无法定价")
    kind = _billing_kind(cost_prices, billing_type)
    unit, unit_size = _normalized_unit(cost_prices.get("unit"), kind)
    tiers = _cost_tiers(cost_prices, kind)
    return {
        "billing_type": kind,
        "mode": "tiered" if tiers else "flat",
        "dimensions": [
            {
                "key": key,
                "unit": unit,
                "unit_size": unit_size,
                "required": True,
            }
            for key in _billable_dimensions(cost_prices, kind)
        ],
        "tiers": [{"max_tokens": tier.get("max_tokens")} for tier in tiers or []],
    }


def _average_decimal(values: list[Any], field_name: str) -> Decimal:
    parsed = [parse_decimal(value, field_name) for value in values]
    if not parsed:
        raise _invalid(f"成本价缺少计价维度: {field_name}")
    with localcontext() as ctx:
        ctx.prec = 32
        return sum(parsed, Decimal(0)) / Decimal(len(parsed))


def _scaled_canonical_cost(
    cost_prices: dict[str, Any], kind: str, markup_rate: Decimal
) -> dict[str, Any]:
    dims = _billable_dimensions(cost_prices, kind)
    result: dict[str, Any] = {}
    if kind == "usage":
        tiers = _cost_tiers(cost_prices, kind)
        for key in dims:
            if _is_price_scalar(key, cost_prices.get(key)):
                result[key] = _scale_value(cost_prices[key], markup_rate, key)
        if tiers:
            sale_tiers: list[dict[str, Any]] = []
            for index, tier in enumerate(tiers):
                if not isinstance(tier, dict):
                    raise _invalid(f"tiers[{index}] 必须是对象")
                item: dict[str, Any] = {}
                if "max_tokens" in tier:
                    item["max_tokens"] = tier["max_tokens"]
                for key in dims:
                    if _is_price_scalar(key, tier.get(key)):
                        item[key] = _scale_value(
                            tier[key], markup_rate, f"tiers[{index}].{key}"
                        )
                if not {"input", "output"} <= set(item):
                    raise _invalid(f"tiers[{index}] 缺少计价维度: input, output")
                sale_tiers.append(item)
            result["tiers"] = sale_tiers
        if not result:
            raise _invalid("成本价缺少计价维度")
        return result

    for key in dims:
        source: Any = None
        if kind == "omni":
            source = cost_prices.get(key)
        elif kind in {"embedding", "rerank"}:
            source = cost_prices.get("input")
            if not _is_price_scalar("input", source):
                source = cost_prices.get("batch_input")
        elif kind == "per_call":
            source = cost_prices.get("per_call")
            variants = cost_prices.get("variants")
            if not _is_price_scalar("per_call", source):
                if isinstance(variants, list) and variants:
                    prices = []
                    for index, variant in enumerate(variants):
                        if not isinstance(variant, dict):
                            raise _invalid(f"variants[{index}] 必须是对象")
                        prices.append(variant.get("price"))
                    average = _average_decimal(prices, "variants[].price")
                    with localcontext() as ctx:
                        ctx.prec = 32
                        result[key] = format_decimal(average * markup_rate)
                    continue
                raise _invalid(f"成本价缺少计价维度: {key}")
        elif kind == "asr":
            source = cost_prices.get("audio_input")
        else:
            source = cost_prices.get("input")
            if not _is_price_scalar("input", source):
                source = cost_prices.get("audio_input")
        if not _is_price_scalar(key, source):
            raise _invalid(f"成本价缺少计价维度: {key}")
        result[key] = _scale_value(source, markup_rate, key)
    return result


def markup_sale_prices(
    cost_prices: dict[str, Any],
    markup_rate: Decimal,
    billing_type: str | None = None,
) -> dict[str, Any]:
    kind = _billing_kind(cost_prices, billing_type)
    return _scaled_canonical_cost(cost_prices, kind, markup_rate)


def _normalize_sale_tiers(
    cost_tiers: list[Any],
    sale_tiers: Any,
    *,
    dims: tuple[str, ...],
) -> list[dict[str, Any]]:
    if not isinstance(sale_tiers, list):
        raise _invalid("sale_prices.tiers 必须是数组")
    if len(sale_tiers) != len(cost_tiers):
        raise _invalid("sale_prices.tiers 档位数量必须与成本阶梯一致")
    normalized: list[dict[str, Any]] = []
    for index, (cost_tier, sale_tier) in enumerate(zip(cost_tiers, sale_tiers, strict=True)):
        if not isinstance(cost_tier, dict) or not isinstance(sale_tier, dict):
            raise _invalid(f"tiers[{index}] 必须是对象")
        if cost_tier.get("max_tokens") != sale_tier.get("max_tokens"):
            raise _invalid(f"tiers[{index}].max_tokens 必须与成本阶梯一致")
        tier_dims = [
            key for key in dims if _is_price_scalar(key, cost_tier.get(key))
        ]
        if not {"input", "output"} <= set(tier_dims):
            raise _invalid(f"tiers[{index}] 成本价缺少计价维度: input, output")
        missing = sorted(set(tier_dims) - set(sale_tier))
        if missing:
            joined = ", ".join(missing)
            raise _invalid(f"tiers[{index}] 缺少售价维度: {joined}")
        unknown = sorted(set(sale_tier) - set(tier_dims) - {"max_tokens"})
        if unknown:
            joined = ", ".join(unknown)
            raise _invalid(f"tiers[{index}] 包含未知售价维度: {joined}")
        item: dict[str, Any] = {}
        if "max_tokens" in cost_tier:
            item["max_tokens"] = cost_tier["max_tokens"]
        for key in sorted(tier_dims):
            item[key] = format_decimal(
                parse_decimal(sale_tier[key], f"tiers[{index}].{key}")
            )
        normalized.append(item)
    return normalized


def validate_override_sale_prices(
    cost_prices: dict[str, Any], billing_type: str, sale_prices: Any
) -> dict[str, Any]:
    if not isinstance(sale_prices, dict):
        raise _invalid("sale_prices 必须是对象")
    kind = _billing_kind(cost_prices, billing_type)
    dims = _billable_dimensions(cost_prices, kind)
    provided = set(sale_prices) - {"tiers"}
    unknown = sorted(provided - set(dims))
    if unknown:
        joined = ", ".join(unknown)
        raise _invalid(f"sale_prices 包含未知售价维度: {joined}")
    normalized: dict[str, Any] = {}
    for key in sorted(provided):
        normalized[key] = format_decimal(
            parse_decimal(sale_prices[key], f"sale_prices.{key}")
        )
    cost_tiers = _cost_tiers(cost_prices, kind)
    sale_tiers = sale_prices.get("tiers")
    if cost_tiers:
        if sale_tiers is None:
            raise _invalid("sale_prices 缺少 tiers")
        normalized["tiers"] = _normalize_sale_tiers(cost_tiers, sale_tiers, dims=dims)
        return normalized
    if sale_tiers is not None:
        raise _invalid("成本价没有阶梯，sale_prices 不应包含 tiers")
    missing = sorted(set(dims) - provided)
    if missing:
        joined = ", ".join(missing)
        raise _invalid(f"sale_prices 缺少售价维度: {joined}")
    return normalized


def _normalized_unit(unit: str | None, billing_type: str | None) -> tuple[str, int]:
    normalized = str(unit or "").strip().lower()
    if normalized in {"per_1m_tokens", "per_million_tokens"}:
        return "token", 1_000_000
    if normalized == "per_1k_tokens":
        return "token", 1_000
    if normalized in {"per_token", "token"}:
        return "token", 1
    if normalized in {"character", "per_character"}:
        return "character", 1
    if normalized == "per_1k_characters":
        return "character", 1_000
    if normalized in {"per_second", "second"}:
        return "second", 1
    if normalized in {"per_minute", "minute"}:
        return "minute", 1
    if normalized in {"per_image", "image"}:
        return "image", 1
    if normalized in {"per_call", "per_request", "call", "request"}:
        return "call", 1
    if billing_type in {"usage", "embedding", "rerank"}:
        return "token", 1_000_000
    if billing_type in {"asr", "tts"}:
        return "second", 1
    return "call", 1


def unit_bases_for(cost_prices: dict[str, Any] | None, billing_type: str | None) -> dict[str, Any]:
    cost = cost_prices or {}
    try:
        kind = _billing_kind(cost, billing_type)
    except BusinessException:
        kind = None
    unit, size = _normalized_unit(cost.get("unit"), billing_type or kind)
    dimensions = list(_billable_dimensions(cost, kind)) if kind else price_dimensions(cost)
    if (
        kind in {"embedding", "rerank"}
        and _is_price_scalar("batch_input", cost.get("batch_input"))
        and "batch_input" not in dimensions
    ):
        dimensions.append("batch_input")
    if not dimensions:
        return {"default": {"unit": unit, "unit_size": size}}
    return {key: {"unit": unit, "unit_size": size} for key in dimensions}


def currency_of(cost_prices: dict[str, Any] | None, fallback: str = "CNY") -> str:
    value = str((cost_prices or {}).get("currency") or fallback).strip().upper()
    return value[:3] if value else fallback


def pricing_signature(pricing: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(pricing, dict):
        return None
    result: dict[str, Any] = {}
    for key, value in pricing.items():
        if _is_price_scalar(key, value):
            try:
                result[key] = format_decimal(parse_decimal(value, key), min_places=0)
            except BusinessException:
                result[key] = value
        elif key == "tiers" and isinstance(value, list):
            tiers: list[Any] = []
            for tier in value:
                if not isinstance(tier, dict):
                    tiers.append(tier)
                    continue
                normalized_tier: dict[str, Any] = {}
                for tier_key, tier_value in tier.items():
                    if _is_price_scalar(tier_key, tier_value):
                        try:
                            normalized_tier[tier_key] = format_decimal(
                                parse_decimal(tier_value, tier_key), min_places=0
                            )
                        except BusinessException:
                            normalized_tier[tier_key] = tier_value
                    else:
                        normalized_tier[tier_key] = tier_value
                tiers.append(normalized_tier)
            result[key] = tiers
        else:
            result[key] = value
    return result


def normalize_markup_rate(value: Any) -> tuple[Decimal, str]:
    parsed = parse_decimal(value, "markup_rate", allow_zero=False)
    with localcontext() as ctx:
        ctx.prec = 32
        rate = parsed.quantize(Decimal("0.000000001"), rounding=ROUND_HALF_UP)
    if rate <= 0:
        raise _invalid("markup_rate 必须大于 0")
    return rate, format_decimal(rate, min_places=0, max_places=9)


_KNOWN_UNITS = frozenset({
    "per_1m_tokens", "per_million_tokens", "per_1k_tokens", "per_token", "token",
    "character", "per_character", "per_1k_characters", "per_second", "second",
    "per_minute", "minute", "per_image", "image", "per_call", "per_request", "call", "request",
})
_ALLOWED_UNIT_KINDS = {
    "usage": frozenset({"token"}),
    "omni": frozenset({"token"}),
    "embedding": frozenset({"token"}),
    "rerank": frozenset({"token"}),
    "asr": frozenset({"second"}),
    "tts": frozenset({"second", "minute", "token", "character"}),
    "per_call": frozenset({"image", "call", "second"}),
}


def ensure_supported_dimensions(
    cost_prices: dict[str, Any] | None, billing_type: str | None
) -> None:
    if not isinstance(cost_prices, dict) or not cost_prices:
        raise _invalid("模型缺少有效成本价，无法定价")
    if not billing_type:
        raise _invalid("模型缺少计费类型，无法定价")
    kind = _billing_kind(cost_prices, billing_type)
    currency = cost_prices.get("currency")
    if currency is not None:
        if not isinstance(currency, str) or currency.strip().upper() != "CNY":
            raise _invalid("成本价币种必须是 CNY")
    unit = cost_prices.get("unit")
    if unit is not None:
        if not isinstance(unit, str) or unit.strip().lower() not in _KNOWN_UNITS:
            raise _invalid("成本价单位不受支持")
        allowed = _ALLOWED_UNIT_KINDS.get(kind)
        if allowed is not None and _normalized_unit(unit, kind)[0] not in allowed:
            raise _invalid("成本价单位与计费类型不匹配")

    if kind == "usage":
        tiers = cost_prices.get("tiers")
        top_dims = {
            key
            for key in ("input", "output", "cache_read")
            if _is_price_scalar(key, cost_prices.get(key))
        }
        for key in top_dims:
            parse_decimal(cost_prices[key], key)
        if tiers is not None:
            if not isinstance(tiers, list) or not tiers:
                raise _invalid("成本价阶梯必须是非空数组")
            previous = -1
            for index, tier in enumerate(tiers):
                if not isinstance(tier, dict):
                    raise _invalid(f"tiers[{index}] 必须是对象")
                ceiling = tier.get("max_tokens")
                if ceiling is None:
                    if index != len(tiers) - 1:
                        raise _invalid(f"tiers[{index}].max_tokens 只能末档为空")
                elif type(ceiling) is not int or ceiling <= previous:
                    raise _invalid(f"tiers[{index}].max_tokens 无效")
                else:
                    previous = ceiling
                tier_dims = {
                    key
                    for key in ("input", "output", "cache_read")
                    if _is_price_scalar(key, tier.get(key))
                }
                if not {"input", "output"} <= tier_dims:
                    raise _invalid(f"tiers[{index}] 缺少计价维度: input, output")
                for key in tier_dims:
                    parse_decimal(tier[key], f"tiers[{index}].{key}")
        elif not {"input", "output"} <= top_dims:
            missing = sorted({"input", "output"} - top_dims)
            raise _invalid(f"成本价缺少计价维度: {', '.join(missing)}")
        return

    if kind == "omni":
        missing = [key for key in OMNI_KEYS if not _is_price_scalar(key, cost_prices.get(key))]
        if missing:
            raise _invalid(f"成本价缺少计价维度: {', '.join(missing)}")
        for key in OMNI_KEYS:
            parse_decimal(cost_prices[key], key)
        return

    if kind in {"embedding", "rerank"}:
        if _is_price_scalar("input", cost_prices.get("input")):
            parse_decimal(cost_prices["input"], "input")
        elif _is_price_scalar("batch_input", cost_prices.get("batch_input")):
            parse_decimal(cost_prices["batch_input"], "batch_input")
        else:
            raise _invalid("成本价缺少计价维度: input")
        return

    if kind == "per_call":
        has_price = False
        if _is_price_scalar("per_call", cost_prices.get("per_call")):
            parse_decimal(cost_prices["per_call"], "per_call")
            has_price = True
        variants = cost_prices.get("variants")
        if isinstance(variants, list) and variants:
            for index, variant in enumerate(variants):
                if not isinstance(variant, dict):
                    raise _invalid(f"variants[{index}] 必须是对象")
                if not _is_price_scalar("price", variant.get("price")):
                    raise _invalid(f"variants[{index}].price 必须是数字")
                parse_decimal(variant["price"], f"variants[{index}].price")
            has_price = True
        if not has_price:
            raise _invalid("成本价缺少计价维度: per_call")
        return

    if kind == "asr":
        if not _is_price_scalar("audio_input", cost_prices.get("audio_input")):
            raise _invalid("成本价缺少计价维度: audio_input")
        parse_decimal(cost_prices["audio_input"], "audio_input")
        return

    if _is_price_scalar("input", cost_prices.get("input")):
        parse_decimal(cost_prices["input"], "input")
    elif _is_price_scalar("audio_input", cost_prices.get("audio_input")):
        parse_decimal(cost_prices["audio_input"], "audio_input")
    else:
        raise _invalid("成本价缺少计价维度: input")


__all__ = [
    "OMNI_KEYS",
    "currency_of",
    "ensure_supported_dimensions",
    "format_decimal",
    "markup_sale_prices",
    "normalize_markup_rate",
    "parse_decimal",
    "price_dimensions",
    "pricing_signature",
    "sale_price_schema",
    "scale_price_payload",
    "unit_bases_for",
    "validate_override_sale_prices",
]
