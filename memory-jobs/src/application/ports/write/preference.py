"""Ports of the normal write's preference side branch (API parity).

The API's ``WritePipeline.run`` starts a parallel preference task before
pruning/file preprocessing. It gates on the memory config switch, the message
being a user message with a ``memory_message_id``, a resolved preference
domain, and a keyword hit; then extracts/applies atomic preferences to the
user's ``:Preference`` nodes and best-effort writes one PREFERENCE display
event. Failure never fails the main graph write.

The application layer owns the pure rules (keyword gate, prompt runner
validation, update application, result counters); adapters here cover the
closed-set ontology resources, prompts, Neo4j storage, the PostgreSQL domain
lookup and the PostgreSQL display table.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class PreferenceOntology:
    """Closed sets and prompt payloads of one bundled preference domain."""

    domain: str
    subjects: tuple[str, ...]
    situation_keys: tuple[str, ...]
    allowed_modes: tuple[str, ...]
    subjects_json: str
    situation_keys_json: str
    display: Mapping[str, Any] = field(default_factory=dict)


class PreferenceOntologyLoader(Protocol):
    """Load one bundled ``coding`` / ``general`` ontology."""

    def load(self, domain: str) -> PreferenceOntology: ...


class PreferenceItemLike(Protocol):
    """The two persisted fields of one atomic preference."""

    mode: str
    preference_text: str


@dataclass(frozen=True, slots=True)
class PreferenceNode:
    """A persisted ``:Preference`` bucket (keyed by user/domain/subject/situation)."""

    id: str
    end_user_id: str
    domain: str
    subject: str
    situation_key: str
    mode: tuple[str, ...]
    preference_text: tuple[str, ...]
    preference_text_all: str | None
    status: str
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if len(self.mode) != len(self.preference_text):
            raise ValueError(
                "Preference node mode/text arrays have different lengths"
            )


class PreferenceStore(Protocol):
    """Neo4j persistence of one preference bucket, with projection events."""

    def get(
        self,
        *,
        end_user_id: str,
        domain: str,
        subject: str,
        situation_key: str,
    ) -> PreferenceNode | None: ...

    def create_if_absent(
        self,
        *,
        end_user_id: str,
        domain: str,
        subject: str,
        situation_key: str,
        items: Sequence[PreferenceItemLike],
    ) -> tuple[PreferenceNode, bool]: ...

    def update(
        self,
        node: PreferenceNode,
        items: Sequence[PreferenceItemLike],
    ) -> PreferenceNode | None: ...


class PreferencePrompts(Protocol):
    """Render the P1 (identify) and P2 (plan update) prompts."""

    def identify_prompt(
        self,
        *,
        domain: str,
        subjects_json: str,
        situation_keys_json: str,
        context_messages_json: str,
        current_user_message_json: str,
    ) -> str: ...

    def plan_update_prompt(
        self,
        *,
        domain: str,
        existing_node_json: str,
        incoming_preference_json: str,
    ) -> str: ...


class PreferenceDomainLookup(Protocol):
    """Database side of the preference gate (API ``gating.py``)."""

    def ontology_supported(self) -> bool | None:
        """Whether the ontology tables exist; ``None`` when probing failed."""
        ...

    def lookup(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        conversation_id: str,
    ) -> tuple[str | None, bool, bool | None]:
        """Return ``(domain, is_default_fallback, found)`` for one conversation.

        ``found`` is ``False`` when the app row does not exist, ``None`` when the
        lookup itself failed.
        """
        ...


class PreferenceDisplayWriter(Protocol):
    """Insert one PREFERENCE row into the API-owned display events table."""

    def write(
        self,
        *,
        end_user_id: str,
        operation_id: UUID,
        details: Mapping[str, int],
        occurred_at: datetime,
    ) -> None: ...


__all__ = [
    "PreferenceDisplayWriter",
    "PreferenceDomainLookup",
    "PreferenceItemLike",
    "PreferenceNode",
    "PreferenceOntology",
    "PreferenceOntologyLoader",
    "PreferencePrompts",
    "PreferenceStore",
]