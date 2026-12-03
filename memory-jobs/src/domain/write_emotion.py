"""Pure shared emotion inheritance value rules; no task or storage dependency."""

from __future__ import annotations

from dataclasses import dataclass

from src.domain.shared.emotion_vocabulary import (
    match_emotion_keywords,
    normalize_emotion_type,
)


@dataclass(frozen=True, slots=True)
class InheritedEmotion:
    emotion_type: str
    emotion_intensity: float | None


def _normalize_score(score: object) -> float | None:
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return None
    value = float(score)
    if value != value:
        return None
    return round(min(1.0, max(0.0, value)), 4)


def build_inherited_emotion(emotion: object, score: object) -> InheritedEmotion | None:
    code = normalize_emotion_type(emotion)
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


__all__ = [
    "InheritedEmotion",
    "build_inherited_emotion",
    "build_statement_emotion_fields",
]