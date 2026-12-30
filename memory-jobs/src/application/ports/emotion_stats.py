"""Storage contracts for the nightly dialogue emotion sync."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from src.application.ports.shared.reservation import Reservation


@dataclass(frozen=True, slots=True)
class DialogueEmotion:
    dialogue_id: str
    created_at: datetime
    emotion: str


class DialogueEmotionSource(Protocol):
    def dialogues(self, user_id: str, start: datetime, end: datetime) -> list[DialogueEmotion]: ...


class EmotionStatsRepository(Protocol):
    def active_user_ids(self, since: datetime) -> list[str]: ...

    def has_dialogue(self, user_id: str, start: datetime, end: datetime) -> bool: ...

    def upsert(self, user_id: str, rows: list[DialogueEmotion]) -> int: ...


class EmotionReservation(Reservation, Protocol):
    def is_owner(self, subject: str, token: str) -> bool: ...
