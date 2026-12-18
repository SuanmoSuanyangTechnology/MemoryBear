"""Pure shared emotion inheritance value rules; no task or storage dependency."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from src.domain.shared.emotion_vocabulary import (
    match_emotion_keywords,
    normalize_emotion_leaf,
)

#: API parity: the write mode a Dialogue carries when the fast path stored it.
FAST_WRITE_MODE = "fast"

#: API parity: the mode the normal path writes.
NORMAL_WRITE_MODE = "normal"

#: API parity: every Dialogue id starts with this, which is also how a fast
#: slot is recognised before any query happens.
DIALOGUE_ID_PREFIX = "Dialog_"


@dataclass(frozen=True, slots=True)
class InheritedEmotion:
    emotion_type: str
    emotion_intensity: float | None


@dataclass(frozen=True, slots=True)
class DialogueEmotionRow:
    """The emotion values a Dialogue node carries, plus how it was written."""

    emotion: object = None
    emotion_score: object = None
    write_mode: str | None = None


@dataclass(frozen=True, slots=True)
class DialogueEmotionFetchResult:
    """Split of the requested ids by what the database said about them.

    ``rows`` holds the fast ones that can be inherited; a node that exists but
    is not ``fast`` has been taken over by the normal path and must not be
    inherited; an id that was not found means the fast write will land later,
    which the post-commit hand-shake covers.
    """

    rows: dict[str, DialogueEmotionRow] = field(default_factory=dict)
    superseded_ids: tuple[str, ...] = ()
    unresolved_ids: tuple[str, ...] = ()
    query_failed: bool = False

    @property
    def reason(self) -> str | None:
        """Why nothing was inherited, most actionable first (API parity)."""

        if self.query_failed:
            return "query_error"
        if self.unresolved_ids:
            return "not_found"
        if self.superseded_ids:
            return "superseded_by_normal"
        return None


def _normalize_score(score: object) -> float | None:
    """API parity: accept numeric strings too (``float`` conversion inside try)."""

    if score is None or isinstance(score, bool):
        return None
    try:
        value = float(score)
    except (TypeError, ValueError):
        return None
    if math.isnan(value):
        return None
    return round(min(1.0, max(0.0, value)), 4)


def build_inherited_emotion(emotion: object, score: object) -> InheritedEmotion | None:
    """API parity: the Dialogue's emotion is a leaf code, old labels normalize."""
    code = normalize_emotion_leaf(emotion)
    if code is None:
        return None
    return InheritedEmotion(code, 0.0 if code == "neutral" else _normalize_score(score))


def build_statement_emotion_fields(
    statement_text: object, inherited: InheritedEmotion
) -> dict[str, object]:
    return dict(
        emotion_type=inherited.emotion_type,
        emotion_intensity=inherited.emotion_intensity,
        emotion_keywords=match_emotion_keywords(statement_text, inherited.emotion_type),
        emotion_subject="self",
        emotion_target=None,
    )


def is_inheritable_dialogue_id(dialogue_id: object) -> bool:
    """Whether an id could have a fast counterpart at all.

    A ``#`` marks a collision suffix the API appends when two messages share a
    slot; those are not fast-write ids and carry no emotion to inherit.
    """

    return (
        isinstance(dialogue_id, str)
        and dialogue_id.startswith(DIALOGUE_ID_PREFIX)
        and "#" not in dialogue_id
    )


def apply_inherited_emotions(
    statement_nodes: Sequence[object],
    chunk_nodes: Sequence[object],
    dialogue_emotions: Mapping[str, DialogueEmotionRow],
) -> int:
    """Write the inherited emotion onto ``user`` statements, in place.

    Only ``speaker == "user"`` statements inherit: the emotion is the user's, and
    the assistant's turn has its own pruning branch. A statement whose Dialogue
    row is missing, superseded, or whose emotion does not normalise keeps its
    original (empty) values.

    Returns the number of statements actually written.
    """

    chunk_to_dialog = {
        getattr(chunk, "id", None): getattr(chunk, "dialog_id", None)
        for chunk in chunk_nodes
    }
    inherited_cache: dict[str, InheritedEmotion | None] = {}
    written = 0
    for node in statement_nodes:
        if getattr(node, "speaker", None) != "user":
            continue
        dialogue_id = chunk_to_dialog.get(getattr(node, "chunk_id", None))
        if not isinstance(dialogue_id, str):
            continue
        row = dialogue_emotions.get(dialogue_id)
        if row is None or row.write_mode != FAST_WRITE_MODE:
            continue
        if dialogue_id not in inherited_cache:
            inherited_cache[dialogue_id] = build_inherited_emotion(
                row.emotion, row.emotion_score
            )
        inherited = inherited_cache[dialogue_id]
        if inherited is None:
            continue
        for name, value in build_statement_emotion_fields(
            getattr(node, "statement", None), inherited
        ).items():
            setattr(node, name, value)
        written += 1
    return written


def select_normal_side_backfills(
    dialogue_states: Mapping[str, object],
    statement_nodes: Sequence[object],
    chunk_nodes: Sequence[object],
) -> list[tuple[str, object, object]]:
    """Pick the dialogues whose statements still need the fast write's emotion.

    This is the other half of the hand-shake: the fast write landed *between*
    the Step 3.4 query and this commit, so the query could not see it. The
    pre-write state recorded by the commit tells us it was fast and had an
    emotion, and the statements that are still empty are the ones to fill.

    Dialogues Step 3.4 already inherited from are filtered out in memory, so no
    second round trip is made for them.

    Returns ``(dialogue_id, prev_emotion, prev_emotion_score)``, sorted by id.
    """

    chunk_to_dialog = {
        getattr(chunk, "id", None): getattr(chunk, "dialog_id", None)
        for chunk in chunk_nodes
    }
    pending: set[str] = set()
    for node in statement_nodes:
        if getattr(node, "speaker", None) != "user":
            continue
        if getattr(node, "emotion_type", None) is not None:
            continue
        dialogue_id = chunk_to_dialog.get(getattr(node, "chunk_id", None))
        if isinstance(dialogue_id, str):
            pending.add(dialogue_id)

    selected: list[tuple[str, object, object]] = []
    for dialogue_id in sorted(pending):
        if not is_inheritable_dialogue_id(dialogue_id):
            continue
        state = dialogue_states.get(dialogue_id)
        if state is None:
            continue
        if getattr(state, "prev_write_mode", None) != FAST_WRITE_MODE:
            continue
        prev_emotion = getattr(state, "prev_emotion", None)
        if prev_emotion is None:
            continue
        selected.append(
            (dialogue_id, prev_emotion, getattr(state, "prev_emotion_score", None))
        )
    return selected


__all__ = [
    "DIALOGUE_ID_PREFIX",
    "DialogueEmotionFetchResult",
    "DialogueEmotionRow",
    "FAST_WRITE_MODE",
    "InheritedEmotion",
    "NORMAL_WRITE_MODE",
    "apply_inherited_emotions",
    "build_inherited_emotion",
    "build_statement_emotion_fields",
    "is_inheritable_dialogue_id",
    "select_normal_side_backfills",
]
