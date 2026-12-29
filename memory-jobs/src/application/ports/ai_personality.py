"""Contracts for the AI personality jobs."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel


class Candidate(BaseModel):
    end_user_id: str
    workspace_id: str
    source_version: str


class CandidatePage(BaseModel):
    items: list[Candidate]
    next_after_id: str | None


class Preference(BaseModel):
    id: str
    domain: str
    subject: str
    situation_key: str
    mode: list[str]
    preference_text: list[str]
    status: str
    updated_at: datetime | None = None


class Evidence(Candidate):
    metadata: dict[str, list[str]]
    preferences: list[Preference]


class SourceChanged(Exception):
    """The source changed before reading or publishing."""


class StaleBatch(Exception):
    """An equal or newer evaluation has already been published."""


class PersonalityEnterprise(Protocol):
    def candidates(self, after_id: str | None, limit: int) -> CandidatePage: ...

    def evidence(self, user: str, workspace: str, version: str | None) -> Evidence: ...

    def publish(self, batch: dict[str, Any], *, allow_repeat: bool) -> None: ...


@dataclass(frozen=True)
class PersonalityModel:
    model_id: UUID
    tenant_id: UUID


class PersonalityConfig(Protocol):
    def load(self, workspace: str) -> PersonalityModel | None:
        """Return None for disabled, raise ValueError for invalid configuration."""
        ...


class ScanCursor(Protocol):
    def read(self) -> str | None: ...
    def save(self, after_id: str | None) -> None: ...
