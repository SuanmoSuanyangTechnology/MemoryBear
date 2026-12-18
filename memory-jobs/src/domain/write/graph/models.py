"""Graph node and edge values for the write pipeline.

Trimmed port of the API's ``app/core/memory/models/graph_models.py``: it keeps
exactly the fields the Neo4j writer and the extraction pipeline use, so the two
write paths produce the same node shapes. Field names match the Cypher
parameters in ``graph_write_queries`` — a rename here silently writes ``null``.

Edges and nodes stay mutable on purpose: the writer rewrites entity ids (and the
edge endpoints that point at them) when it reuses an existing "用户"/"AI助手" node.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.domain.shared.emotion_vocabulary import normalize_emotion_leaf

#: ISO 8601 with a 1-4 digit year, so historical dates (e.g. 755 AD) survive.
_ISO_PATTERN = re.compile(
    r"^(\d{1,4})-(\d{2})-(\d{2})"
    r"(?:T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(?:Z|([+-]\d{2}:\d{2}))?)?"
)


def parse_historical_datetime(value: Any) -> Any:
    """Parse an ISO string into ``datetime``, tolerating historical years.

    ``datetime.fromisoformat`` rejects 1-3 digit years and Neo4j hands back its
    own ``DateTime`` type, so both are normalised here. Unparseable strings
    become ``None``, matching the API parser: an invalid date from the LLM
    degrades to null instead of failing node validation.
    """

    if value is None:
        return None
    if hasattr(value, "to_native"):
        return value.to_native()
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return value

    match = _ISO_PATTERN.match(value)
    if match:
        try:
            year = int(match.group(1))
            month = int(match.group(2))
            day = int(match.group(3))
            hour = int(match.group(4)) if match.group(4) else 0
            minute = int(match.group(5)) if match.group(5) else 0
            second = int(match.group(6)) if match.group(6) else 0
            microsecond = (
                int(match.group(7).ljust(6, "0")[:6]) if match.group(7) else 0
            )
            tzinfo = UTC if ("Z" in value or match.group(8)) else None
            return datetime(
                year, month, day, hour, minute, second, microsecond, tzinfo=tzinfo
            )
        except (ValueError, OverflowError):
            return None

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001 - API parity: unparseable becomes null
        return None


def validate_aliases(value: Any) -> list[str]:
    """API ``validate_aliases``: keep trimmed unique non-empty strings."""

    if value is None or not isinstance(value, list):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for alias in value:
        if alias and isinstance(alias, (str, int, float)):
            cleaned = str(alias).strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
    return result


def _as_property(value: Any) -> Any:
    """Neo4j properties are scalars, lists or maps — never model instances."""

    if isinstance(value, BaseModel):
        return value.model_dump()
    if isinstance(value, Mapping):
        return {key: _as_property(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_as_property(item) for item in value]
    return value


class Edge(BaseModel):
    """Base edge: identity, endpoints, tenant and run provenance."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: str = Field(default_factory=lambda: uuid4().hex)
    source: str
    target: str
    end_user_id: str
    run_id: str = Field(default_factory=lambda: uuid4().hex)
    created_at: datetime


class StatementChunkEdge(Edge):
    """``Chunk -[:CONTAINS]-> Statement``."""


class StatementEntityEdge(Edge):
    """``Statement -[:REFERENCES_ENTITY]-> ExtractedEntity``."""

    connect_strength: str = "Strong"


class EntityEntityEdge(Edge):
    """``ExtractedEntity -[:EXTRACTED_RELATIONSHIP]-> ExtractedEntity``."""

    relation_type: str
    relation_type_id: int | None = None
    relation_type_surface: str = ""
    relation_type_description: str = ""
    relation_value: str | None = None
    statement: str = ""
    source_statement_id: str = ""
    valid_at: datetime | None = None
    invalid_at: datetime | None = None

    @field_validator("valid_at", "invalid_at", mode="before")
    @classmethod
    def _parse_temporal(cls, value: Any) -> Any:
        return parse_historical_datetime(value)


class PerceptualEdge(Edge):
    """``Chunk|ExtractedEntity -[:HAS_PERCEPTUAL]-> Perceptual``.

    ``source_type`` selects which Cypher the writer uses, because the two shapes
    have different endpoint labels but the same relationship name.
    """

    perceptual_type: str
    perceptual_type_id: int
    source_type: str = "entity"


class AssistantPrunedEdge(Edge):
    """``AssistantOriginal -[:PRUNED_TO]-> AssistantPruned``."""

    pair_id: str


class AssistantConversationEdge(Edge):
    """``AssistantOriginal -[:BELONGS_TO_CONVERSATION]-> Conversation``."""


class UserSourceEdge(Edge):
    """``UserSource -[:HAS_ORIGINAL_CONTENT]-> ExtractedEntity``."""


class Node(BaseModel):
    """Base node: identity, display name, tenant and run provenance."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: str
    name: str
    end_user_id: str
    run_id: str = Field(default_factory=lambda: uuid4().hex)
    created_at: datetime


class DialogueNode(Node):
    """One conversation turn persisted by the normal or the fast pipeline."""

    ref_id: str = ""
    content: str
    dialog_embedding: list[float] | None = None
    config_id: int | str | None = None
    write_mode: str = "normal"
    emotion: str | None = None
    emotion_score: float | None = Field(default=None, ge=0.0, le=1.0)

    @field_validator("emotion", mode="before")
    @classmethod
    def _normalize_emotion(cls, value: Any) -> Any:
        # Unknown legacy labels collapse to None instead of raising: a bad
        # emotion must never fail a write that is otherwise valid.
        return normalize_emotion_leaf(value)


class ChunkNode(Node):
    """A chunk of one dialogue, the unit statements are extracted from."""

    dialog_id: str
    content: str
    speaker: str | None = None
    chunk_embedding: list[float] | None = None
    sequence_number: int = 0
    metadata: dict = Field(default_factory=dict)


class StatementNode(Node):
    """One extracted statement; the primary memory unit."""

    chunk_id: str
    stmt_type: str
    statement: str
    speaker: str | None = None

    emotion_intensity: float | None = Field(default=None, ge=0.0, le=1.0)
    emotion_target: str | None = None
    emotion_subject: str | None = None
    emotion_type: str | None = None
    emotion_keywords: list[str] = Field(default_factory=list)

    #: API ``TemporalInfo`` value (``STATIC``/``DYNAMIC``/``ATEMPORAL``).
    temporal_info: Any = None
    valid_at: datetime | None = None
    invalid_at: datetime | None = None
    dialog_at: datetime | None = None

    has_unsolved_reference: bool = False
    is_permanent: bool = False

    statement_embedding: list[float] | None = None
    chunk_embedding: list[float] | None = None
    connect_strength: str = "Strong"
    config_id: int | str | None = None
    relevence_info: Any = None

    importance_score: float = Field(default=0.5, ge=0.0, le=1.0)
    activation_value: float | None = Field(default=None, ge=0.0, le=1.0)
    access_history: list[str] = Field(default_factory=list)
    last_access_time: str | None = None
    access_count: int = Field(default=0, ge=0)

    @field_validator("valid_at", "invalid_at", "dialog_at", mode="before")
    @classmethod
    def _parse_temporal(cls, value: Any) -> Any:
        return parse_historical_datetime(value)

    @field_validator("emotion_type", mode="before")
    @classmethod
    def _normalize_emotion(cls, value: Any) -> Any:
        return normalize_emotion_leaf(value)

    @field_validator("emotion_subject", mode="before")
    @classmethod
    def _validate_emotion_subject(cls, value: Any) -> Any:
        if value is None:
            return value
        valid_subjects = ["self", "other", "object"]
        if value not in valid_subjects:
            raise ValueError(
                f"emotion_subject must be one of {valid_subjects}, got {value}"
            )
        return value

    @field_validator("emotion_keywords", mode="before")
    @classmethod
    def _validate_emotion_keywords(cls, value: Any) -> Any:
        if value is None:
            return []
        if not isinstance(value, list):
            return []
        return value[:3]

    @field_validator("temporal_info", "relevence_info", mode="before")
    @classmethod
    def _flatten_metadata(cls, value: Any) -> Any:
        return _as_property(value)


class ExtractedEntityNode(Node):
    """A person, object, concept or event mentioned by statements."""

    entity_idx: int = 0
    entity_type: str = ""
    type_id: int | None = None
    type_description: str = ""
    description: str = ""
    example: str = ""
    statement_id: str = ""
    aliases: list[str] = Field(default_factory=list)
    name_embedding: list[float] | None = None
    connect_strength: str = "Strong"
    importance_score: float | None = Field(default=0.5, ge=0.0, le=1.0)
    activation_value: float | None = Field(default=None, ge=0.0, le=1.0)
    access_history: list[str] = Field(default_factory=list)
    last_access_time: str | None = None
    access_count: int = 0
    is_explicit_memory: bool = False
    extraction_count: int = 1
    delete_at: datetime | None = None
    config_id: int | str | None = None

    @field_validator("aliases", mode="before")
    @classmethod
    def _validate_aliases_field(cls, value: Any) -> Any:
        return validate_aliases(value)


class PerceptualNode(Node):
    """A multimodal file summarised into a perceptual memory."""

    perceptual_type: int = 0
    file_path: str = ""
    file_name: str = ""
    file_ext: str = ""
    summary: str = ""
    keywords: list[str] = Field(default_factory=list)
    topic: str = ""
    domain: str = ""
    file_type: str = ""
    summary_embedding: list[float] | None = None


class MemorySummaryNode(Node):
    """A chunk-level summary node derived from statements."""

    dialog_id: str = ""
    chunk_ids: list[str] = Field(default_factory=list)
    content: str = ""
    memory_type: str | None = None
    summary_embedding: list[float] | None = None
    metadata: dict = Field(default_factory=dict)
    config_id: int | str | None = None
    importance_score: float = Field(default=0.5, ge=0.0, le=1.0)
    activation_value: float | None = Field(default=None, ge=0.0, le=1.0)
    access_history: list[str] = Field(default_factory=list)
    last_access_time: str | None = None
    access_count: int = 1


class AssistantOriginalNode(Node):
    """The assistant turn exactly as received, before pruning."""

    pair_id: str = ""
    dialog_id: str = ""
    text: str = ""


class AssistantPrunedNode(Node):
    """The assistant turn after pruning; keeps the embedding of what survived."""

    pair_id: str = ""
    dialog_id: str = ""
    text: str = ""
    memory_type: str = ""
    text_embedding: list[float] | None = None


class ConversationNode(BaseModel):
    """Hub node grouping one conversation's assistant originals."""

    id: str
    name: str = ""
    end_user_id: str
    conversation_id: str
    run_id: str = Field(default_factory=lambda: uuid4().hex)
    created_at: datetime


class UserSourceNode(Node):
    """The user's original text, kept verbatim for traceability."""

    message_seq: int = 0
    original_text: str = ""
    pruned_text: str = ""
    text_embedding: list[float] | None = None


class MemoryGraphWriteCommand(BaseModel):
    """Everything one extraction produced, grouped for a single transaction."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    dialogue_nodes: list[DialogueNode] = Field(default_factory=list)
    chunk_nodes: list[ChunkNode] = Field(default_factory=list)
    statement_nodes: list[StatementNode] = Field(default_factory=list)
    entity_nodes: list[ExtractedEntityNode] = Field(default_factory=list)
    perceptual_nodes: list[PerceptualNode] = Field(default_factory=list)
    entity_edges: list[EntityEntityEdge] = Field(default_factory=list)
    statement_chunk_edges: list[StatementChunkEdge] = Field(default_factory=list)
    statement_entity_edges: list[StatementEntityEdge] = Field(default_factory=list)
    perceptual_edges: list[PerceptualEdge] = Field(default_factory=list)
    assistant_original_nodes: list[AssistantOriginalNode] = Field(default_factory=list)
    assistant_pruned_nodes: list[AssistantPrunedNode] = Field(default_factory=list)
    assistant_pruned_edges: list[AssistantPrunedEdge] = Field(default_factory=list)
    conversation_nodes: list[ConversationNode] = Field(default_factory=list)
    assistant_conversation_edges: list[AssistantConversationEdge] = Field(
        default_factory=list
    )
    user_source_nodes: list[UserSourceNode] = Field(default_factory=list)
    user_source_edges: list[UserSourceEdge] = Field(default_factory=list)


class DialogueWriteState(BaseModel):
    """State of a Dialogue node *before* this write touched it.

    The fast/normal handshake reads it to decide whether a statement's emotion
    must be backfilled after a late-arriving write.
    """

    prev_write_mode: str | None = None
    prev_emotion: str | None = None
    prev_emotion_score: float | None = None


class GraphWriteResult(BaseModel):
    """Identities a committed transaction actually changed."""

    node_ids: dict[str, list[str]] = Field(default_factory=dict)
    relationship_count: int = 0
    dialogue_states: dict[str, DialogueWriteState] = Field(default_factory=dict)

    @property
    def affected_node_count(self) -> int:
        return sum(len(ids) for ids in self.node_ids.values())


__all__ = [
    "AssistantConversationEdge",
    "AssistantOriginalNode",
    "AssistantPrunedEdge",
    "AssistantPrunedNode",
    "ChunkNode",
    "ConversationNode",
    "DialogueNode",
    "DialogueWriteState",
    "Edge",
    "EntityEntityEdge",
    "ExtractedEntityNode",
    "GraphWriteResult",
    "MemoryGraphWriteCommand",
    "MemorySummaryNode",
    "Node",
    "PerceptualEdge",
    "PerceptualNode",
    "StatementChunkEdge",
    "StatementEntityEdge",
    "StatementNode",
    "UserSourceEdge",
    "UserSourceNode",
    "parse_historical_datetime",
]
