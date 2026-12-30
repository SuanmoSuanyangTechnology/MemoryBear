"""Normalize ontology edits to one policy and a selection per primary emotion."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from .contracts import LEAF_TO_PRIMARY, PRIMARY_TO_LEAVES, normalize_emotion_leaf

PRIMARY_ORDER = tuple(PRIMARY_TO_LEAVES)


class EmotionCodeError(ValueError):
    """A submitted emotion code or selected leaf is invalid."""


def selected_leaves(primary: str, codes: Collection[str]) -> tuple[str, ...]:
    """Project stored selections in taxonomy order, ignoring foreign codes."""
    return tuple(leaf for leaf in PRIMARY_TO_LEAVES.get(primary, ()) if leaf in codes)


def expand_strategy_inputs(
    inputs: Sequence[tuple[str, Sequence[str] | None]],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Validate selections. Legacy leaf submissions may share a primary."""
    covered = []
    primaries: set[str] = set()
    claimed: set[str] = set()
    for code, selected in inputs:
        if code in PRIMARY_TO_LEAVES:
            if code in primaries or claimed.intersection(PRIMARY_TO_LEAVES[code]):
                raise EmotionCodeError(f"emotion_code 不可重复：{code}")
            primaries.add(code)
            domain = PRIMARY_TO_LEAVES[code]
            normalized = set()
            for item in domain if selected is None else selected:
                leaf = normalize_emotion_leaf(item)
                if leaf is None or leaf not in domain:
                    raise EmotionCodeError(f"无效的 selected_secondary_codes：{item}")
                normalized.add(leaf)
            covered.append((code, tuple(leaf for leaf in domain if leaf in normalized)))
        else:
            leaf = normalize_emotion_leaf(code)
            if leaf is None:
                raise EmotionCodeError(f"无效的 emotion_code：{code}")
            if selected is not None:
                raise EmotionCodeError(f"叶子情绪不接受二级选择：{code}")
            primary = LEAF_TO_PRIMARY[leaf]
            if leaf in claimed or primary in primaries:
                raise EmotionCodeError(f"emotion_code 不可重复：{leaf}")
            claimed.add(leaf)
            covered.append((primary, (leaf,)))
    return tuple(covered)


@dataclass(frozen=True, slots=True)
class StrategySubmission:
    emotion_code: str
    tone: str | None = None
    do_list: Sequence[str] | None = None
    avoid_list: Sequence[str] | None = None
    selected_secondary_codes: Sequence[str] | None = None


@dataclass(frozen=True, slots=True)
class PrimaryStrategyWrite:
    emotion_code: str
    tone: str | None
    do_list: tuple[str, ...] | None
    avoid_list: tuple[str, ...] | None
    selected_secondary_codes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StrategyWritePlan:
    writes: tuple[PrimaryStrategyWrite, ...]
    deletes: tuple[str, ...]


StoredPolicy = tuple[str, Sequence[str], Sequence[str], Sequence[str]]


def plan_strategy_writes(
    submissions: Sequence[StrategySubmission], stored: Mapping[str, StoredPolicy],
) -> StrategyWritePlan:
    """Replace the submitted snapshot. Omitted policy fields use catalog defaults."""
    if not submissions:
        raise EmotionCodeError("情绪策略至少 1 条")
    covered = expand_strategy_inputs(
        [(item.emotion_code, item.selected_secondary_codes) for item in submissions]
    )
    groups: dict[str, list[tuple[StrategySubmission, tuple[str, ...]]]] = {}
    for item, (primary, leaves) in zip(submissions, covered, strict=True):
        groups.setdefault(primary, []).append((item, leaves))

    writes = []
    for primary, rows in groups.items():
        item, leaves = rows[0]
        if len(rows) > 1:
            # Legacy leaf submissions follow the same precedence as the migration.
            by_leaf = {codes[0]: row for row, codes in rows}
            leaves = selected_leaves(primary, by_leaf)
            item = by_leaf[leaves[0]]
        doing = None if item.do_list is None else tuple(item.do_list)
        avoiding = None if item.avoid_list is None else tuple(item.avoid_list)
        if primary in stored:
            tone, do_list, avoid_list, selection = stored[primary]
            if (item.tone, doing, avoiding, leaves) == (
                tone, tuple(do_list), tuple(avoid_list), tuple(selection),
            ):
                continue
        writes.append(PrimaryStrategyWrite(primary, item.tone, doing, avoiding, leaves))
    deletes = tuple(code for code in PRIMARY_ORDER if code in stored and code not in groups)
    return StrategyWritePlan(tuple(writes), deletes)
