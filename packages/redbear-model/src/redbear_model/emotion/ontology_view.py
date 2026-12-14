"""Ontology-facing views over the leaf-keyed emotion taxonomy.

Storage keys emotion strategy rows by leaf code, in both ``emotion_basic_element``
and ``ontology_emotion_strategy``. The ontology CRUD edits one primary at a time
and lets the operator tick which of its leaves carry a strategy, so the API layer
needs two pure translations:

- expand a submitted primary row into the leaf rows it covers;
- collapse stored leaf rows back into one row per primary.

Only codes and static policies live here. Labels, polarity overrides and catalog
rows stay in the calling service, which owns its storage.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from .contracts import LEAF_TO_PRIMARY, PRIMARY_TO_LEAVES, normalize_emotion_leaf
from .taxonomy import PRIMARY_DEFAULT_POLICIES

PRIMARY_ORDER: tuple[str, ...] = tuple(PRIMARY_TO_LEAVES)
"""The seven primary codes in taxonomy order."""

_LEAF_ORDER = {code: index for index, code in enumerate(LEAF_TO_PRIMARY)}


class EmotionCodeError(ValueError):
    """A submitted emotion code or leaf selection is not a valid taxonomy value."""


def is_primary(code: str) -> bool:
    """Whether a submitted code addresses a primary rather than a single leaf.

    ``neutral`` names both a primary and its only leaf, so a primary always wins;
    for that one code the two readings cover the same leaf anyway.
    """
    return code in PRIMARY_TO_LEAVES


def primary_policy(primary: str) -> tuple[str, str, tuple[str, ...], tuple[str, ...]]:
    """Static default policy of a primary as ``(polarity, tone, do, avoid)``.

    Not seeded into storage: the thirty-leaf migration seeds leaves only, so a
    primary-level default is answered from content.
    """
    polarity, tone, do_list, avoid_list = PRIMARY_DEFAULT_POLICIES[primary]
    return polarity, tone, tuple(do_list), tuple(avoid_list)


def expand_strategy_inputs(
    inputs: Sequence[tuple[str, Sequence[str] | None]],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Validate submitted ``(emotion_code, selected_secondary_codes)`` rows.

    Returns the leaves each row covers, in submission order. A primary covers its
    ticked leaves, or every leaf when the field is omitted; a leaf covers itself
    and accepts no selection. Raises :class:`EmotionCodeError` for an unknown
    code, a selection outside the row's own primary, an empty selection, or a
    leaf claimed twice (which happens when a primary and one of its leaves are
    both submitted).
    """
    covered: list[tuple[str, tuple[str, ...]]] = []
    claimed: set[str] = set()
    for code, selected in inputs:
        leaves = _leaves_for(code, selected)
        overlap = claimed.intersection(leaves)
        if overlap:
            first = min(overlap, key=_LEAF_ORDER.__getitem__)
            raise EmotionCodeError(f"emotion_code 不可重复：{first}")
        claimed.update(leaves)
        covered.append((code, leaves))
    return tuple(covered)


def _leaves_for(code: str, selected: Sequence[str] | None) -> tuple[str, ...]:
    if not is_primary(code):
        leaf = normalize_emotion_leaf(code)
        if leaf is None:
            raise EmotionCodeError(f"无效的 emotion_code：{code}")
        if selected is not None:
            raise EmotionCodeError(f"叶子情绪不接受二级选择：{code}")
        return (leaf,)
    domain = PRIMARY_TO_LEAVES[code]
    if selected is None:
        return domain
    if not selected:
        raise EmotionCodeError("情绪策略至少选择 1 个二级情绪")
    leaves = []
    for item in selected:
        leaf = normalize_emotion_leaf(item)
        if leaf not in domain:
            raise EmotionCodeError(f"无效的 selected_secondary_codes：{item}")
        leaves.append(leaf)
    return tuple(sorted(dict.fromkeys(leaves), key=_LEAF_ORDER.__getitem__))


def resolve_row_policy(
    code: str,
    tone: str | None,
    do_list: Sequence[str] | None,
    avoid_list: Sequence[str] | None,
) -> tuple[str | None, Sequence[str] | None, Sequence[str] | None]:
    """Fill an omitted field on a primary row from the primary's static default.

    A primary row speaks for its whole group, so every leaf it covers must land on
    the same policy; falling back to each leaf's own catalog row would split the
    group. A leaf row keeps whatever it omitted for the caller's catalog fallback.
    """
    if not is_primary(code):
        return tone, do_list, avoid_list
    _polarity, default_tone, default_do, default_avoid = PRIMARY_DEFAULT_POLICIES[code]
    return (
        default_tone if tone is None else tone,
        default_do if do_list is None else do_list,
        default_avoid if avoid_list is None else avoid_list,
    )


StoredPolicy = tuple[str | None, Sequence[str] | None, Sequence[str] | None]
"""A stored leaf row as ``(tone, do, avoid)``; ``None`` when a column is empty."""


@dataclass(frozen=True, slots=True)
class StrategySubmission:
    """One submitted strategy row: a primary with its ticked leaves, or a leaf.

    A leaf row keeps the code it was submitted under; ``selected_secondary_codes``
    is only read for a primary, and its omission means "every leaf of the primary".
    """

    emotion_code: str
    tone: str | None = None
    do_list: Sequence[str] | None = None
    avoid_list: Sequence[str] | None = None
    selected_secondary_codes: Sequence[str] | None = None


@dataclass(frozen=True, slots=True)
class StrategyLeafWrite:
    """One selected leaf that needs an insert or update."""

    emotion_code: str
    tone: str | None
    do_list: tuple[str, ...] | None
    avoid_list: tuple[str, ...] | None


@dataclass(frozen=True, slots=True)
class StrategyWritePlan:
    """The leaf rows a strategy submission writes and the stored rows it drops."""

    writes: tuple[StrategyLeafWrite, ...]
    deletes: tuple[str, ...]


def plan_strategy_writes(
    submissions: Sequence[StrategySubmission],
    stored: Mapping[str, StoredPolicy],
) -> StrategyWritePlan:
    """Turn submitted rows into leaf writes against the rows already stored.

    A primary is the unit the CRUD edits, and its row arrives carrying the policy
    of its first configured leaf plus the leaves it holds. When the submission
    still matches exactly that, nothing about the group may change: sibling leaves
    keep their historic policies and no row is rewritten. Any other primary, and
    every leaf row, writes its policy to each leaf it covers. Stored codes outside
    the taxonomy are left alone; only valid leaves the submission no longer covers
    are deleted.

    Returns the writes in submission order and the deletions in taxonomy order.
    Raises :class:`EmotionCodeError` for an empty submission or invalid
    codes or selections as defined by :func:`expand_strategy_inputs`.
    """
    if not submissions:
        raise EmotionCodeError("情绪策略至少 1 条")
    covered = expand_strategy_inputs(
        [(item.emotion_code, item.selected_secondary_codes) for item in submissions]
    )
    configured = dict(group_leaf_codes(stored))
    writes: list[StrategyLeafWrite] = []
    claimed: set[str] = set()
    for item, (code, leaves) in zip(submissions, covered, strict=True):
        claimed.update(leaves)
        policy = resolve_row_policy(code, item.tone, item.do_list, item.avoid_list)
        # Match the detail projection, never compare sibling policies.
        if configured.get(code) == leaves and _policy_key(policy) == _policy_key(stored[leaves[0]]):
            continue
        tone, do_list, avoid_list = policy
        do = None if do_list is None else tuple(do_list)
        avoid = None if avoid_list is None else tuple(avoid_list)
        writes.extend(StrategyLeafWrite(leaf, tone, do, avoid) for leaf in leaves)
    deletes = tuple(code for code in LEAF_TO_PRIMARY if code in stored and code not in claimed)
    return StrategyWritePlan(tuple(writes), deletes)


def _policy_key(policy: StoredPolicy) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    tone, do_list, avoid_list = policy
    return (tone or "", tuple(do_list or ()), tuple(avoid_list or ()))


def group_leaf_codes(codes: Iterable[str]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Group stored leaf codes under their primaries, in canonical order.

    Unknown codes are skipped: a stray stored row should not break a read. The
    result only contains primaries that actually have a row, and each group's
    leaves keep taxonomy order.
    """
    grouped: dict[str, list[str]] = {}
    for code in dict.fromkeys(codes):
        primary = LEAF_TO_PRIMARY.get(code)
        if primary is not None:
            grouped.setdefault(primary, []).append(code)
    return tuple(
        (primary, tuple(sorted(grouped[primary], key=_LEAF_ORDER.__getitem__)))
        for primary in PRIMARY_ORDER
        if primary in grouped
    )
