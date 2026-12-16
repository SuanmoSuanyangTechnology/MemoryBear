"""LLM extractor for one graph-write unit.

Ported from the API's extraction engine, keeping the same three model calls and
the same post-processing rules, but synchronous: the worker runs
``--pool=threads`` and every adapter it owns is blocking.

Order, and why it is this order:

1. **statements** — one call for the whole message. The prompt returns the
   atomic propositions plus their temporal bounds; a failure here is fatal
   because there would be nothing to write.
2. **classification** — three fields per statement (type / temporal kind /
   unresolved reference). The API asks three small BERT models first and falls
   back to the chat model; the small models are not wired here, so every
   statement takes the fallback path, which is the same prompt and the same
   validation the API applies after a small-model failure.
3. **triplets** — one call per statement, producing the entities it mentions and
   the relations between them. A relation is only kept when both of its
   endpoints were extracted for the same statement, or it would dangle.

Temporal post-processing is applied after classification, not inside the
prompt, because it resolves a conflict the prompt can produce: a statement the
classifier calls atemporal must not carry dates, and a static one keeps only
``valid_at``. Doing it here keeps the rule in one place, as in the API.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from src.application.ports.shared.chat_model import ChatModel
from src.application.ports.write.graph import (
    ExtractedUnit,
    GraphExtractionPrompts,
)
from src.application.write.graph.extraction_schemas import (
    StatementClassificationResponse,
    StatementExtractionResponse,
    TripletExtractionResponse,
)
from src.domain.write_alerts import ExtractionAlert

logger = logging.getLogger(__name__)

_STATEMENT_SYSTEM_PROMPT = (
    "You are an expert at extracting and labeling atomic statements "
    "from conversational text. Return valid JSON conforming to the schema."
)
_TRIPLET_SYSTEM_PROMPT = (
    "You are an expert at extracting knowledge triplets and entities "
    "from text. Follow the provided instructions carefully and return valid JSON."
)
_CLASSIFICATION_SYSTEM_PROMPT = (
    "You are a statement classifier. Output only valid JSON "
    "with exactly three fields per the schema."
)

_STATEMENT_TYPE_VALUES = frozenset({"FACT", "OPINION", "OTHER"})
_TEMPORAL_TYPE_VALUES = frozenset({"STATIC", "DYNAMIC", "ATEMPORAL"})

#: Names the prompts use for the end user. A relation whose subject is one of
#: these must not read as an alias of somebody else: the user is always the
#: canonical entity, never somebody's alias.
_USER_PLACEHOLDER_NAMES = frozenset({"用户", "我", "user", "i"})

#: ``TripletPredicate.ALIAS_OF`` — id and canonical name, as the triplet prompt
#: numbers them.
_ALIAS_OF_ID = 1
_ALIAS_OF_NAME = "别名属于"


class ExtractionFailed(RuntimeError):
    """A critical extraction step failed; the unit cannot be written.

    Distinct from a degraded branch: nothing is committed, so the worker's
    failure handling applies instead of a partial write.

    ``alert`` is the notification-center classification — which allow-listed
    code/stage/impact/model_type describes this failure. It defaults to the
    model call failing, which is what a bare ``except`` around a provider call
    means; the parse branches override it.
    """

    def __init__(self, *args: object, alert: ExtractionAlert | None = None) -> None:
        super().__init__(*args)
        self.alert = alert or ExtractionAlert.model_call_failed(
            detail=type(self).__name__
        )


@dataclass(frozen=True, slots=True)
class LlmGraphExtractor:
    """Turn one message into statements, entities and relations."""

    model: ChatModel
    prompts: GraphExtractionPrompts
    #: 1-3, from the memory config's ``statement_granularity``.
    granularity: int | None = None
    include_dialogue_context: bool = True
    max_dialogue_context_chars: int = 2000

    def extract(
        self,
        *,
        dialogue_id: str,
        content: str,
        speaker: str,
        language: str,
        config_id: str,
        end_user_id: str,
        run_id: str,
        context_before: Sequence[Mapping[str, Any]] = (),
        context_after: Sequence[Mapping[str, Any]] = (),
        dialog_at: datetime | None = None,
    ) -> ExtractedUnit:
        """Run the three calls and return the unit in content terms."""

        del config_id, run_id  # the extractor is stateless; ids are the caller's
        if not content.strip():
            return ExtractedUnit()

        supporting_context = _supporting_context(context_before, context_after)
        statements = self._extract_statements(
            chunk_id=dialogue_id,
            end_user_id=end_user_id,
            content=content,
            language=language,
            dialog_at=dialog_at,
            supporting_context=supporting_context,
        )

        statement_items: list[dict[str, Any]] = []
        entity_items: list[dict[str, Any]] = []
        relation_items: list[dict[str, Any]] = []
        seen_entities: dict[str, dict[str, Any]] = {}

        for index, statement in enumerate(statements):
            statement_id = f"{dialogue_id}:{index}"
            classification = self._classify(
                statement_text=statement.statement, language=language
            )
            valid_at, invalid_at = _resolve_temporal(statement, classification)

            trap = self._extract_triplets(
                statement_id=statement_id,
                text=statement.statement,
                speaker=speaker,
                language=language,
                dialog_at=dialog_at,
                valid_at=valid_at,
                invalid_at=invalid_at,
                has_unsolved_reference=classification.has_unsolved_reference,
                supporting_context=supporting_context,
            )

            names: list[str] = []
            for entity in trap.entities:
                name = entity.name.strip()
                if not name:
                    continue
                names.append(name)
                key = name.lower()
                known = seen_entities.get(key)
                if known is None:
                    seen_entities[key] = {
                        "name": name,
                        "description": entity.description,
                        "entity_type": entity.type,
                        "type_id": entity.type_id,
                        "type_description": entity.type_description,
                        "is_explicit_memory": entity.is_explicit_memory,
                        "statement_id": statement_id,
                    }
                    entity_items.append(seen_entities[key])
                else:
                    # A later statement may describe the same entity better; the
                    # first mention owns the id, so only fill what is missing.
                    if not known["description"] and entity.description:
                        known["description"] = entity.description
                    if not known["entity_type"] and entity.type:
                        known["entity_type"] = entity.type

            statement_items.append(
                {
                    "statement": statement.statement,
                    "statement_id": statement_id,
                    "stmt_type": classification.statement_type,
                    "speaker": speaker,
                    "temporal_info": {
                        "temporal_type": classification.temporal_type,
                        "valid_at": valid_at,
                        "invalid_at": invalid_at,
                    },
                    # The prompt speaks "NULL"; the graph stores an absent date
                    # as absent, so the tombstone never becomes a Neo4j property.
                    "valid_at": valid_at,
                    "invalid_at": invalid_at,
                    "has_unsolved_reference": classification.has_unsolved_reference,
                    "is_permanent": statement.is_permanent,
                    "entities": names,
                }
            )

            by_index = {entity.entity_idx: entity for entity in trap.entities}
            for position, entity in enumerate(trap.entities):
                by_index.setdefault(position, entity)

            for triplet in trap.triplets:
                source = by_index.get(triplet.subject_id)
                target = by_index.get(triplet.object_id)
                if source is None or target is None:
                    # One endpoint the model never declared would dangle in the
                    # graph; the API drops these too.
                    logger.debug(
                        "dropping triplet with unknown endpoint: %s -> %s",
                        triplet.subject_id,
                        triplet.object_id,
                    )
                    continue
                source_name, target_name = _orient_alias(
                    subject=source.name.strip(),
                    predicate=triplet.predicate,
                    predicate_id=triplet.predicate_id,
                    object_name=target.name.strip(),
                )
                relation_items.append(
                    {
                        "source": source_name,
                        "target": target_name,
                        "relation_type": triplet.predicate,
                        "relation_type_id": triplet.predicate_id,
                        "relation_type_surface": triplet.predicate_surface,
                        "relation_type_description": triplet.predicate_description,
                        "statement": statement.statement,
                        "source_statement_id": statement_id,
                        "valid_at": valid_at,
                        "invalid_at": invalid_at,
                    }
                )

        return ExtractedUnit(
            statements=tuple(statement_items),
            entities=tuple(entity_items),
            relations=tuple(relation_items),
        )

    # ── statements ──────────────────────────────────────────────

    def _extract_statements(
        self,
        *,
        chunk_id: str,
        end_user_id: str,
        content: str,
        language: str,
        dialog_at: datetime | None,
        supporting_context: Mapping[str, Any],
    ) -> list[Any]:
        prompt = self.prompts.statement_extraction(
            chunk_content=content,
            input_json={
                "chunk_id": chunk_id,
                "end_user_id": end_user_id,
                "dialog_at": dialog_at.isoformat() if dialog_at else "",
                "target_content": content,
                "supporting_context": supporting_context,
            },
            language=language,
        )
        try:
            parsed = self.model.call_structured(
                [
                    {"role": "system", "content": _STATEMENT_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                StatementExtractionResponse,
            )
        except ValidationError as exc:
            # The model answered; the answer did not fit the schema.
            raise ExtractionFailed(
                f"statement extraction returned an unusable result: {exc}",
                alert=ExtractionAlert.structured_result_parse_failed(
                    detail=type(exc).__name__
                ),
            ) from exc
        except Exception as exc:  # noqa: BLE001 - the port's failures are opaque
            raise ExtractionFailed(
                f"statement extraction failed: {exc}",
                alert=ExtractionAlert.model_call_failed(detail=type(exc).__name__),
            ) from exc

        statements = getattr(parsed, "statements", None)
        if statements is None:
            raise ExtractionFailed(
                "statement extraction returned no statements field",
                alert=ExtractionAlert.structured_result_parse_failed(
                    detail="missing statements field"
                ),
            )
        return list(statements)

    # ── classification ──────────────────────────────────────────

    def _classify(
        self, *, statement_text: str, language: str
    ) -> StatementClassificationResponse:
        """Fill the three per-statement fields with the fallback classifier."""

        prompt = self.prompts.statement_classification(
            statement_text=statement_text, language=language
        )
        try:
            parsed = self.model.call_structured(
                [
                    {"role": "system", "content": _CLASSIFICATION_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                StatementClassificationResponse,
            )
        except ValidationError as exc:
            raise ExtractionFailed(
                f"statement classification returned an unusable result: {exc}",
                alert=ExtractionAlert.structured_result_parse_failed(
                    detail=type(exc).__name__
                ),
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise ExtractionFailed(
                f"statement classification failed: {exc}",
                alert=ExtractionAlert.model_call_failed(detail=type(exc).__name__),
            ) from exc

        statement_type = (getattr(parsed, "statement_type", "") or "").strip().upper()
        temporal_type = (getattr(parsed, "temporal_type", "") or "").strip().upper()
        has_reference = getattr(parsed, "has_unsolved_reference", None)
        if statement_type not in _STATEMENT_TYPE_VALUES:
            raise ExtractionFailed(
                f"classifier returned an unknown statement_type: {statement_type!r}",
                alert=ExtractionAlert.structured_result_parse_failed(
                    detail="unknown statement_type"
                ),
            )
        if temporal_type not in _TEMPORAL_TYPE_VALUES:
            raise ExtractionFailed(
                f"classifier returned an unknown temporal_type: {temporal_type!r}",
                alert=ExtractionAlert.structured_result_parse_failed(
                    detail="unknown temporal_type"
                ),
            )
        if not isinstance(has_reference, bool):
            raise ExtractionFailed(
                "classifier returned a non-boolean has_unsolved_reference",
                alert=ExtractionAlert.structured_result_parse_failed(
                    detail="non-boolean has_unsolved_reference"
                ),
            )

        return StatementClassificationResponse(
            statement_type=statement_type,
            temporal_type=temporal_type,
            has_unsolved_reference=has_reference,
        )

    # ── triplets ────────────────────────────────────────────────

    def _extract_triplets(
        self,
        *,
        statement_id: str,
        text: str,
        speaker: str,
        language: str,
        dialog_at: datetime | None,
        valid_at: str | None,
        invalid_at: str | None,
        has_unsolved_reference: bool,
        supporting_context: Mapping[str, Any],
    ) -> TripletExtractionResponse:
        prompt = self.prompts.triplet_extraction(
            statement=text,
            speaker=speaker,
            input_json={
                "statement_id": statement_id,
                "statement_text": text,
                "speaker": speaker,
                "dialog_at": dialog_at.isoformat() if dialog_at else "",
                # The prompt is written against the "NULL" tombstone, so an
                # absent date is spelled the way it expects.
                "valid_at": valid_at or "NULL",
                "invalid_at": invalid_at or "NULL",
                "has_unsolved_reference": has_unsolved_reference,
                "supporting_context": supporting_context,
            },
            language=language,
        )
        try:
            parsed = self.model.call_structured(
                [
                    {"role": "system", "content": _TRIPLET_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                TripletExtractionResponse,
            )
        except ValidationError as exc:
            raise ExtractionFailed(
                f"triplet extraction returned an unusable result: {exc}",
                alert=ExtractionAlert.structured_result_parse_failed(
                    detail=type(exc).__name__
                ),
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise ExtractionFailed(
                f"triplet extraction failed: {exc}",
                alert=ExtractionAlert.model_call_failed(detail=type(exc).__name__),
            ) from exc

        if parsed is None:
            return TripletExtractionResponse()
        return parsed


def _or_none(value: str) -> str | None:
    """Map the prompts' ``NULL`` tombstone onto "no date"."""

    stripped = value.strip()
    return None if not stripped or stripped.upper() == "NULL" else stripped


def _supporting_context(
    before: Sequence[Mapping[str, Any]], after: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """The window the prompts see, in before → after order.

    The target message sits between the halves, so keeping them separate (rather
    than concatenated) lets the prompt tell "what was said earlier" from "what
    was said next" — and pronoun resolution depends on that.
    """

    def _rows(items: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
        return [
            {"role": str(item.get("role") or ""), "msg": str(item.get("content") or "")}
            for item in items
        ]

    return {"before_msgs": _rows(before), "after_msgs": _rows(after)}


def _resolve_temporal(statement: Any, classification: Any) -> tuple[str | None, str | None]:
    """Apply the classifier's verdict to the dates the prompt proposed.

    The prompt and the classifier disagree in practice, and the classifier wins:
    an atemporal statement loses both dates, a static one keeps only the start.
    ``DYNAMIC`` keeps whatever the prompt said.

    The prompt's ``NULL`` tombstone is normalised away here, so "no date" is
    ``None`` all the way down and never reaches Neo4j as a property value.
    """

    valid_at = _or_none(str(getattr(statement, "valid_at", "") or ""))
    invalid_at = _or_none(str(getattr(statement, "invalid_at", "") or ""))
    temporal_type = classification.temporal_type
    if temporal_type == "ATEMPORAL":
        return None, None
    if temporal_type == "STATIC":
        return valid_at, None
    return valid_at, invalid_at


def _orient_alias(
    *, subject: str, predicate: str, predicate_id: int | None, object_name: str
) -> tuple[str, str]:
    """Reverse ``user -> 别名属于 -> X`` into ``X -> 别名属于 -> user``.

    The user is the canonical entity and can never be somebody's alias; a model
    that puts the user on the alias end has the direction backwards. Two user
    entities are left alone — neither end can be the alias, so downstream owns
    the decision.
    """

    if predicate_id != _ALIAS_OF_ID and predicate != _ALIAS_OF_NAME:
        return subject, object_name

    subject_is_user = subject.strip().lower() in _USER_PLACEHOLDER_NAMES
    object_is_user = object_name.strip().lower() in _USER_PLACEHOLDER_NAMES
    if not (subject_is_user and not object_is_user):
        return subject, object_name

    logger.debug(
        "reversed an alias triplet with the user on the alias end: %s -> %s",
        subject,
        object_name,
    )
    return object_name, subject


__all__ = ["ExtractionFailed", "LlmGraphExtractor"]
