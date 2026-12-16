"""Structured outputs the extraction prompts are parsed against.

Field names and defaults mirror the API's ``extract_statement`` /
``TripletExtractionResponse`` models, because the same prompts produce the same
JSON on both paths. ``extra="ignore"`` is deliberate: a chatty model that adds a
field must not fail a write that is otherwise usable.
"""

from __future__ import annotations

from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator


class ExtractedStatement(BaseModel):
    """One statement as the model returns it.

    ``statement_id`` / ``speaker`` / ``dialog_at`` are assigned by code, never by
    the model, so they are absent here on purpose.
    """

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    statement: str = Field(
        ...,
        validation_alias=AliasChoices("statement", "statement_text"),
        description="The extracted statement text",
    )
    has_emotional_state: bool = False
    is_permanent: bool = False
    valid_at: str = "NULL"
    invalid_at: str = "NULL"


class StatementExtractionResponse(BaseModel):
    """A batch of statements for one chunk."""

    model_config = ConfigDict(extra="ignore")

    statements: list[ExtractedStatement] = Field(default_factory=list)

    @field_validator("statements", mode="before")
    @classmethod
    def _drop_empty(cls, value: Any) -> Any:
        """Discard entries the model emitted without any text.

        Keeping them would create empty Statement nodes and, worse, would count
        toward the write result a statement nothing can read back.

        Items may arrive as raw dicts (a provider that hands back JSON) or as
        already-built models, so both shapes are inspected; only truly empty ones
        are dropped.
        """

        if not isinstance(value, list):
            return value

        def _has_text(item: Any) -> bool:
            if isinstance(item, dict):
                return bool(item.get("statement") or item.get("statement_text"))
            return bool(getattr(item, "statement", ""))

        return [item for item in value if _has_text(item)]


class TripletEntity(BaseModel):
    """One entity mentioned by a statement."""

    model_config = ConfigDict(extra="ignore")

    entity_idx: int = 0
    name: str
    type: str = ""
    type_id: int | None = None
    type_description: str = ""
    description: str = ""
    is_explicit_memory: bool = False


class ExtractedTriplet(BaseModel):
    """A subject-predicate-object relation between two entities of one statement."""

    model_config = ConfigDict(extra="ignore")

    subject_name: str = ""
    subject_id: int = 0
    predicate: str
    predicate_id: int | None = None
    predicate_surface: str = ""
    predicate_description: str = ""
    object_name: str = ""
    object_id: int = 0


class TripletExtractionResponse(BaseModel):
    """Entities and triplets for one statement."""

    model_config = ConfigDict(extra="ignore")

    triplets: list[ExtractedTriplet] = Field(default_factory=list)
    entities: list[TripletEntity] = Field(default_factory=list)


class StatementClassificationResponse(BaseModel):
    """The three fields the fallback classifier fills in for one statement."""

    model_config = ConfigDict(extra="ignore")

    statement_type: str = Field(..., description="FACT / OPINION / OTHER")
    temporal_type: str = Field(..., description="STATIC / DYNAMIC / ATEMPORAL")
    has_unsolved_reference: bool = Field(..., description="true / false")


__all__ = [
    "ExtractedStatement",
    "ExtractedTriplet",
    "StatementClassificationResponse",
    "StatementExtractionResponse",
    "TripletEntity",
    "TripletExtractionResponse",
]
