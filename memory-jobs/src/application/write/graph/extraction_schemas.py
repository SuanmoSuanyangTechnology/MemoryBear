"""Structured outputs the extraction prompts are parsed against.

Field names, requiredness, defaults, descriptions and model metadata mirror
the API's extraction models (``_ExtractedStatement``,
``triplet_models.Entity/Triplet/TripletExtractionResponse``) so validation
failures retry/fallback and structured-output schemas match the API exactly.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator


class _ExtractedStatement(BaseModel):
    """Raw statement returned by the LLM (stage-1 five fields only).

    statement_type / temporal_type / has_unsolved_reference 已被拆到阶段 2
    （小模型分类器 + 备用 LLM 兜底），statement_id / speaker / dialog_at
    由代码补齐，均不由本阶段 LLM 输出。
    """

    statement: str = Field(
        ...,
        validation_alias=AliasChoices("statement", "statement_text"),
        description="The extracted statement text",
    )
    has_emotional_state: bool = Field(
        False,
        description="Whether the statement reflects user's emotional state",
    )
    is_permanent: bool = Field(
        False,
        description=(
            "Whether the user explicitly requires this statement to be "
            "retained permanently"
        ),
    )
    valid_at: str = Field("NULL", description="ISO 8601 or NULL")
    invalid_at: str = Field("NULL", description="ISO 8601 or NULL")


class _StatementExtractionResponse(BaseModel):
    """Structured LLM response containing a list of extracted statements."""

    statements: list[_ExtractedStatement] = Field(default_factory=list)

    @field_validator("statements", mode="before")
    @classmethod
    def _drop_empty(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value

        def _has_text(item: Any) -> bool:
            if isinstance(item, dict):
                return bool(item.get("statement") or item.get("statement_text"))
            return bool(getattr(item, "statement", ""))

        return [item for item in value if _has_text(item)]


class Entity(BaseModel):
    """Represents an extracted entity from dialogue.

    Attributes:
        id: Unique string identifier for the entity
        entity_idx: Numeric index for the entity
        name: Name of the entity
        name_embedding: Optional embedding vector for the entity name
        type: Type/category of the entity (e.g., 'Person', 'Organization')
        description: Textual description of the entity
        aliases: List of alternative names for the entity (e.g., abbreviations, full names,\x20
                 different language expressions). Extracted during triplet extraction phase.

    Config:
        extra: Ignore extra fields from LLM output
    """

    model_config = ConfigDict(extra="ignore")

    id: str = Field(
        default_factory=lambda: uuid4().hex,
        description="Unique identifier for the entity.",
    )
    entity_idx: int = Field(..., description="Unique identifier for the entity")
    name: str = Field(..., description="Name of the entity")
    name_embedding: list[float] | None = Field(
        None, description="Embedding vector for the entity name"
    )
    type: str = Field(..., description="Type/category of the entity")
    type_id: int | None = Field(
        default=None,
        description=(
            "Ontology ID for entity type (1-13). "
            "None indicates unknown/unmapped type."
        ),
    )
    type_description: str = Field(
        default="", description="Chinese definition of the entity type from ontology"
    )
    description: str = Field(..., description="Description of the entity")
    example: str = Field(
        default="",
        description=(
            "A concise example (around 20 characters) "
            "to help understand the entity"
        ),
    )
    aliases: list[str] = Field(
        default_factory=list,
        description=(
            "Alternative names for this entity (abbreviations, full names, "
            "translations, etc.)"
        ),
    )

    # Explicit Memory Classification
    is_explicit_memory: bool = Field(
        default=False,
        description=(
            "Whether this entity represents explicit/semantic memory "
            "(knowledge, concepts, definitions, theories, principles)"
        ),
    )


class Triplet(BaseModel):
    """Represents an extracted knowledge triplet (subject-predicate-object).

    A triplet represents a relationship between two entities, forming
    the basic unit of knowledge in the knowledge graph.

    Attributes:
        id: Unique string identifier for the triplet
        statement_id: Optional ID of the parent statement (set programmatically)
        subject_name: Name of the subject entity
        subject_id: Numeric ID of the subject entity
        predicate: Relationship/predicate between subject and object
        object_name: Name of the object entity
        object_id: Numeric ID of the object entity
        value: Optional additional value or context for the relationship

    Config:
        extra: Ignore extra fields from LLM output
    """

    model_config = ConfigDict(extra="ignore")

    id: str = Field(
        default_factory=lambda: uuid4().hex,
        description="Unique identifier for the triplet.",
    )
    statement_id: str | None = Field(
        None, description="ID of the parent statement this triplet was extracted from."
    )
    subject_name: str = Field(..., description="Name of the subject entity")
    subject_id: int = Field(..., description="ID of the subject entity")
    predicate: str = Field(
        ..., description="Relationship/predicate between subject and object"
    )
    predicate_id: int | None = Field(
        default=None,
        description=(
            "Ontology ID for predicate (1-13). "
            "None indicates unknown/unmapped predicate."
        ),
    )
    predicate_surface: str = Field(
        ..., description="Source-text relation phrase expressing this predicate"
    )
    predicate_description: str = Field(
        default="", description="Chinese definition of the predicate from ontology"
    )
    object_name: str = Field(..., description="Name of the object entity")
    object_id: int = Field(..., description="ID of the object entity")
    value: str | None = Field(None, description="Additional value or context")


class TripletExtractionResponse(BaseModel):
    """Response model for triplet extraction from LLM.

    This model represents the structured output from the LLM when
    extracting knowledge triplets and entities from statements.

    Attributes:
        triplets: List of extracted knowledge triplets
        entities: List of extracted entities

    Config:
        extra: Ignore extra fields from LLM output
    """

    model_config = ConfigDict(extra="ignore")

    triplets: list[Triplet] = Field(
        default_factory=list, description="List of extracted triplets"
    )
    entities: list[Entity] = Field(
        default_factory=list, description="List of extracted entities"
    )


class _FallbackClassificationResponse(BaseModel):
    """备用 LLM 三字段分类的结构化输出。"""

    statement_type: str = Field(..., description="FACT / OPINION / OTHER")
    temporal_type: str = Field(..., description="STATIC / DYNAMIC / ATEMPORAL")
    has_unsolved_reference: bool = Field(..., description="true / false")


__all__ = [
    "Entity",
    "Triplet",
    "TripletExtractionResponse",
    "_ExtractedStatement",
    "_FallbackClassificationResponse",
    "_StatementExtractionResponse",
]