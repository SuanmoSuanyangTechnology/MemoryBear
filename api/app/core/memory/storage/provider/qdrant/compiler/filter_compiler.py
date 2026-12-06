from collections.abc import Mapping
from datetime import date, datetime, time, timezone
from numbers import Integral, Real
from typing import Any

from qdrant_client import models

from app.core.memory.storage.enums import BackendType, MemoryNodeLabel
from app.core.memory.storage.exceptions import UnsupportedQueryError
from app.core.memory.storage.models import (
    FilterCondition,
    FilterLogic,
    FilterOperator,
    NodeFilter,
)

_RANGE_KEYS = {
    FilterOperator.GT: "gt",
    FilterOperator.GTE: "gte",
    FilterOperator.LT: "lt",
    FilterOperator.LTE: "lte",
}

# Elasticsearch mapping types that hold integers, numbers, dates or strings.
_INTEGER_TYPES = frozenset({"long", "integer", "short", "byte"})
_NUMERIC_TYPES = _INTEGER_TYPES | {"float", "double", "half_float", "scaled_float"}
_DATE_TYPES = frozenset({"date", "date_nanos"})
_STRING_TYPES = frozenset({"keyword", "text"})


def compile_qdrant_filter(
        node_filter: NodeFilter,
        field_types: Mapping[str, str] | None = None,
        label: MemoryNodeLabel | None = None,
) -> models.Filter:
    """Compile a backend-neutral filter into a Qdrant payload filter.

    Semantics follow the Elasticsearch compiler: ``EQ None`` matches a missing
    or null field, and ``NE`` / ``NOT_IN`` only match points that have the
    field. ``field_types`` holds the mapped type of each field (see
    ``schema.get_field_types``) so values are compared the way the field is
    stored, not by their Python type: numbers compare by value (``1`` matches
    a stored ``1.0``) unless the field is mapped as an integer, and values of
    date fields compare as instants whatever their UTC offset. Numbers
    compared with a keyword field are matched as strings, like Elasticsearch.
    """
    return _Compiler(field_types or {}, label).group(node_filter)


def _is_number(value: Any) -> bool:
    return isinstance(value, Real) and not isinstance(value, bool)


def _is_integer(value: Any) -> bool:
    return isinstance(value, Integral) and not isinstance(value, bool)


def _to_datetime(value: Any) -> Any:
    """Normalize date-like values to aware UTC datetimes.

    Naive values are read as UTC, the same rule the document serializer uses.
    Strings that are not ISO-8601 are returned unchanged for Qdrant to parse.
    """
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            return value
    elif isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, time.min)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return value


def _is_empty(field: str) -> models.IsEmptyCondition:
    return models.IsEmptyCondition(is_empty=models.PayloadField(key=field))


def _has_value(field: str) -> models.Filter:
    return models.Filter(must_not=[_is_empty(field)])


class _Compiler:
    def __init__(self, field_types: Mapping[str, str], label: MemoryNodeLabel | None = None) -> None:
        self.field_types = field_types
        self.label = label

    def group(self, node_filter: NodeFilter) -> models.Filter:
        clauses = [
            self.group(expression)
            if isinstance(expression, NodeFilter)
            else self.condition(expression)
            for expression in node_filter.conditions
        ]
        if node_filter.logic == FilterLogic.AND:
            return models.Filter(must=clauses)
        return models.Filter(should=clauses)

    def _compares_as_instant(self, field: str, value: Any) -> bool:
        if isinstance(value, date):
            return True
        return isinstance(value, str) and self.field_types.get(field) in _DATE_TYPES

    def _matches_exactly(self, field: str, value: Any) -> bool:
        """Whether ``MatchValue`` finds every stored value equal to ``value``."""
        if isinstance(value, (bool, str)):
            return not self._compares_as_instant(field, value)
        # An integer only matches stored integers exactly; anywhere a float may
        # be stored a numeric range is needed.
        return _is_integer(value) and self.field_types.get(field) in _INTEGER_TYPES

    def _as_keyword(self, field: str, value: Any) -> Any:
        if self.field_types.get(field) == "keyword" and _is_number(value):
            return str(value)
        return value

    def range(self, field: str, bounds: dict[str, Any]) -> models.FieldCondition:
        values = list(bounds.values())
        mapped = self.field_types.get(field)
        if mapped in _STRING_TYPES:
            raise UnsupportedQueryError(
                BackendType.QDRANT, self.label, f"range on {mapped} field {field!r}"
            )
        if mapped in _NUMERIC_TYPES and not all(_is_number(value) for value in values):
            raise ValueError(
                f"unsupported Qdrant range value for numeric field {field!r}: {values!r}"
            )
        if all(_is_number(value) for value in values):
            return models.FieldCondition(key=field, range=models.Range(**bounds))
        if all(isinstance(value, (str, date)) for value in values):
            return models.FieldCondition(
                key=field,
                range=models.DatetimeRange(
                    **{key: _to_datetime(value) for key, value in bounds.items()}
                ),
            )
        raise ValueError(
            f"unsupported Qdrant range value for field {field!r}: {values!r}"
        )

    def match_value(self, field: str, value: Any) -> models.Condition:
        if self._matches_exactly(field, value):
            return models.FieldCondition(
                key=field,
                match=models.MatchValue(value=value),
            )
        if _is_number(value) or self._compares_as_instant(field, value):
            # Floats and datetimes have no exact-match condition in Qdrant.
            return self.range(field, {"gte": value, "lte": value})
        raise ValueError(
            f"unsupported Qdrant match value for field {field!r}: {value!r}"
        )

    def match_any(self, field: str, values: list[Any]) -> models.Condition:
        if all(self._matches_exactly(field, value) for value in values) and (
            all(isinstance(value, str) for value in values)
            or all(_is_integer(value) for value in values)
        ):
            return models.FieldCondition(
                key=field,
                match=models.MatchAny(any=values),
            )
        return models.Filter(
            should=[self.match_value(field, value) for value in values]
        )

    def condition(self, condition: FilterCondition) -> models.Condition:
        field = condition.field
        operator = condition.operator
        value = condition.value

        if operator in (FilterOperator.EQ, FilterOperator.NE):
            value = self._as_keyword(field, value)
        elif operator in (FilterOperator.IN, FilterOperator.NOT_IN):
            value = [self._as_keyword(field, item) for item in value]

        if operator == FilterOperator.EQ:
            if value is None:
                return _is_empty(field)
            return self.match_value(field, value)
        if operator == FilterOperator.NE:
            if value is None:
                return _has_value(field)
            return models.Filter(
                must_not=[_is_empty(field), self.match_value(field, value)],
            )
        if operator in _RANGE_KEYS:
            return self.range(field, {_RANGE_KEYS[operator]: value})
        if operator == FilterOperator.IN:
            return self.match_any(field, list(value))
        if operator == FilterOperator.NOT_IN:
            return models.Filter(
                must_not=[_is_empty(field), self.match_any(field, list(value))],
            )
        if operator == FilterOperator.EXISTS:
            return _has_value(field) if value else _is_empty(field)

        raise ValueError(f"unsupported Qdrant filter operator: {operator}")
