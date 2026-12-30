"""Sync extraction pipeline port of the API's extraction engine.

Mirrors ``NewExtractionOrchestrator`` + ``StatementTemporalExtractionStep`` +
``TripletExtractionStep``:

1. statement extraction per chunk (critical, 3 attempts, 1s/2s backoff) with
   the LLM fallback classifier after the small-model classifier;
2. triplet extraction per statement (critical step retries, but the
   orchestrator degrades a failed statement to an empty extraction);
3. data assignment back onto chunks/statements with API field values and
   entity embeddings looked up by ``f"{entity_idx}_{name}"``.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from src.application.ports.shared.chat_model import ChatModel
from src.application.write.graph.classifier import (
    ClassificationError,
    StatementClassification,
    StatementClassifier,
)
from src.application.write.graph.dialogue import (
    ChunkData,
    DialogData,
    EntityData,
    StatementData,
    TemporalValidityRange,
    TripletData,
    TripletExtractionInfo,
)
from src.application.write.graph.permanent_memory import match_statement_permanent
from src.application.write.graph.extraction_schemas import (
    TripletExtractionResponse,
    _ExtractedStatement,
    _StatementExtractionResponse,
)
from src.domain.write.graph.ontology import (
    LABEL_DEFINITIONS,
    PREDICATE_DEFINITIONS,
    StatementType,
    TemporalInfo,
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
_USER_PLACEHOLDER_NAMES = frozenset({"用户", "我", "user", "i"})
_ALIAS_OF_ID = 1
_ALIAS_OF_NAME = "别名属于"

_STMT_TYPE_MAP = {
    "FACT": StatementType.FACT.value,
    "OPINION": StatementType.OPINION.value,
    "PREDICTION": StatementType.PREDICTION.value,
    "SUGGESTION": StatementType.SUGGESTION.value,
    "OTHER": StatementType.OTHER.value,
}
_TEMPORAL_MAP = {
    "STATIC": TemporalInfo.STATIC.value,
    "DYNAMIC": TemporalInfo.DYNAMIC.value,
    "ATEMPORAL": TemporalInfo.ATEMPORAL.value,
}


class ExtractionFailed(RuntimeError):
    """A critical extraction step failed; the unit cannot be written."""

    def __init__(self, *args: object, alert: ExtractionAlert | None = None) -> None:
        super().__init__(*args)
        self.alert = alert or ExtractionAlert.model_call_failed(
            detail=type(self).__name__
        )


def _is_structured_parse_error(error: BaseException) -> bool:
    try:
        from langchain_core.exceptions import OutputParserException
    except Exception:  # noqa: BLE001
        OutputParserException = ()  # type: ignore[assignment]
    parse_types = (json.JSONDecodeError, OutputParserException, ValidationError)
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        if isinstance(current, parse_types):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


@dataclass(frozen=True, slots=True)
class LlmGraphExtractor:
    """Run the API's statement/classification/triplet flow synchronously."""

    model: ChatModel
    prompts: Any
    granularity: int | None = None
    include_dialogue_context: bool = True
    max_dialogue_context_chars: int = 2000
    classifier: StatementClassifier | None = None
    model_name: str | None = None
    sleep: Callable[[float], None] = time.sleep

    # ── phase 1: statements + classification ────────────────────────────

    def extract_statements(
        self,
        *,
        dialog: DialogData,
        chunk: ChunkData,
        language: str,
    ) -> list[StatementData]:
        if chunk.speaker == "assistant":
            return []
        input_data = _StatementInput(
            chunk_id=chunk.id,
            end_user_id=dialog.end_user_id,
            target_content=chunk.content,
            dialog_at=chunk.dialog_at or "",
            supporting_context=_supporting_context(dialog),
        )
        return self._run_critical_step(
            "statement_extraction",
            input_data,
            render=self._render_statement_prompt,
            call=self._call_statement_llm,
            parse=self._parse_statements,
            language=language,
        )

    def _render_statement_prompt(
        self, input_data: _StatementInput, language: str
    ) -> str:
        ctx = input_data.supporting_context
        before = ctx.get("before_msgs", [])
        after = ctx.get("after_msgs", [])
        has_any_ctx = bool(before or after)
        dialogue_content = None
        if self.include_dialogue_context and has_any_ctx:
            parts: list[str] = []
            if before:
                parts.append("\n".join(f"{m['role']}: {m['msg']}" for m in before))
            if after:
                parts.append("\n".join(f"{m['role']}: {m['msg']}" for m in after))
            dialogue_content = "\n---\n".join(parts)
        input_json = {
            "chunk_id": input_data.chunk_id,
            "end_user_id": input_data.end_user_id,
            "dialog_at": input_data.dialog_at or "",
            "target_content": input_data.target_content,
            "supporting_context": {
                "before_msgs": [
                    {"role": m["role"], "msg": m["msg"]} for m in before
                ],
                "after_msgs": [
                    {"role": m["role"], "msg": m["msg"]} for m in after
                ],
            },
        }
        return self.prompts.statement_extraction(
            chunk_content=input_data.target_content,
            definitions=LABEL_DEFINITIONS,
            json_schema=_ExtractedStatement.model_json_schema(),
            granularity=self.granularity,
            include_dialogue_context=self.include_dialogue_context,
            dialogue_content=dialogue_content,
            max_dialogue_chars=self.max_dialogue_context_chars,
            language=language,
            input_json=input_json,
        )

    def _call_statement_llm(self, prompt: str) -> Any:
        messages = [
            {"role": "system", "content": _STATEMENT_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]
        return self.model.call_structured(messages, _StatementExtractionResponse)

    def _parse_statements(
        self, raw_response: Any, input_data: _StatementInput, language: str
    ) -> list[StatementData]:
        if not hasattr(raw_response, "statements") or raw_response.statements is None:
            return []
        classifier = self.classifier
        from src.prompts.loader import render_prompt as _render_prompt

        raw_statements = list(raw_response.statements)

        def _classify(stmt: Any) -> StatementClassification:
            if classifier is not None:
                return classifier.classify(
                    stmt.statement, self.model, language, _render_prompt
                )
            # No small-model classifier configured: identical to an
            # unavailable small-model service -> LLM fallback.
            return self._fallback_classify(stmt.statement, language, _render_prompt)

        # API parity: classification runs per statement concurrently; an error
        # aborts parse_response (and thus retries the whole statement step).
        if len(raw_statements) <= 1:
            classifications = [_classify(raw_statements[0])] if raw_statements else []
        else:
            executor = ThreadPoolExecutor(
                max_workers=len(raw_statements),
                thread_name_prefix="statement-classify",
            )
            futures = [executor.submit(_classify, stmt) for stmt in raw_statements]
            gathered: list[StatementClassification | None] = [None] * len(
                raw_statements
            )
            index = {future: position for position, future in enumerate(futures)}
            try:
                for future in as_completed(futures):
                    gathered[index[future]] = future.result()
            except BaseException:
                for future in futures:
                    future.cancel()
                executor.shutdown(wait=False, cancel_futures=True)
                raise
            else:
                executor.shutdown(wait=True)
            classifications = [item for item in gathered if item is not None]

        results: list[StatementData] = []
        for stmt, classification in zip(
            raw_statements, classifications, strict=True
        ):
            valid_at = stmt.valid_at or "NULL"
            invalid_at = stmt.invalid_at or "NULL"
            if classification.temporal_type == "ATEMPORAL":
                valid_at, invalid_at = "NULL", "NULL"
            elif classification.temporal_type == "STATIC":
                invalid_at = "NULL"
            statement_id = uuid.uuid4().hex
            try:
                is_permanent = match_statement_permanent(
                    target_content=input_data.target_content,
                    statement_text=stmt.statement,
                ).matched
            except Exception as exc:  # noqa: BLE001
                logger.warning("Permanent rule matching failed: %s", exc)
                is_permanent = False
            results.append(
                StatementData(
                    id=statement_id,
                    chunk_id=input_data.chunk_id,
                    statement=stmt.statement,
                    speaker="user",
                    stmt_type=classification.statement_type,
                    temporal_info=classification.temporal_type,
                    temporal_validity=TemporalValidityRange(
                        valid_at=None if valid_at == "NULL" else valid_at,
                        invalid_at=None if invalid_at == "NULL" else invalid_at,
                    ),
                    has_unsolved_reference=classification.has_unsolved_reference,
                    is_permanent=is_permanent,
                    dialog_at=input_data.dialog_at or "",
                )
            )
        return results

    def _fallback_classify(
        self, statement_text: str, language: str, render_prompt
    ) -> StatementClassification:
        prompt = render_prompt(
            "statement_classification_fallback",
            input_json=json.dumps(
                {"statement_text": statement_text}, ensure_ascii=False
            ),
            language=language,
        )
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a statement classifier. Output only valid JSON "
                    "with exactly three fields per the schema."
                ),
            },
            {"role": "user", "content": prompt},
        ]
        from src.application.write.graph.extraction_schemas import (
            _FallbackClassificationResponse,
        )

        parsed = self.model.call_structured(messages, _FallbackClassificationResponse)
        stmt_type = (getattr(parsed, "statement_type", "") or "").strip().upper()
        temporal_type = (getattr(parsed, "temporal_type", "") or "").strip().upper()
        if stmt_type not in ("FACT", "OPINION", "OTHER"):
            raise ClassificationError(
                f"fallback LLM invalid statement_type: {stmt_type!r}"
            )
        if temporal_type not in ("STATIC", "DYNAMIC", "ATEMPORAL"):
            raise ClassificationError(
                f"fallback LLM invalid temporal_type: {temporal_type!r}"
            )
        if not isinstance(getattr(parsed, "has_unsolved_reference", None), bool):
            raise ClassificationError("fallback LLM invalid has_unsolved_reference")
        return StatementClassification(
            statement_type=stmt_type,
            temporal_type=temporal_type,
            has_unsolved_reference=parsed.has_unsolved_reference,
        )

    # ── phase 2: triplets ───────────────────────────────────────────────

    def extract_triplets(
        self,
        *,
        dialog: DialogData,
        statement: StatementData,
        language: str,
    ) -> TripletExtractionInfo:
        if statement.speaker == "assistant":
            return TripletExtractionInfo()
        input_data = _TripletInput(
            statement_id=statement.id,
            statement_text=statement.statement,
            statement_type=statement.stmt_type,
            temporal_type=statement.temporal_info,
            supporting_context=_supporting_context(dialog),
            speaker=statement.speaker or "user",
            dialog_at=statement.dialog_at or "",
            valid_at=statement.temporal_validity.valid_at or "NULL",
            invalid_at=statement.temporal_validity.invalid_at or "NULL",
            has_unsolved_reference=statement.has_unsolved_reference,
        )
        try:
            return self._run_critical_step(
                "triplet_extraction",
                input_data,
                render=self._render_triplet_prompt,
                call=self._call_triplet_llm,
                parse=self._parse_triplets,
                language=language,
            )
        except Exception as exc:  # noqa: BLE001 - orchestrator degrades this statement
            logger.error(
                "Triplet extraction failed for statement %s: %s",
                statement.id,
                exc,
            )
            return TripletExtractionInfo()

    def _render_triplet_prompt(
        self, input_data: _TripletInput, language: str
    ) -> str:
        ctx = input_data.supporting_context
        before = ctx.get("before_msgs", [])
        after = ctx.get("after_msgs", [])
        parts: list[str] = []
        if before:
            parts.append("\n".join(f"{m['role']}: {m['msg']}" for m in before))
        if after:
            parts.append("\n".join(f"{m['role']}: {m['msg']}" for m in after))
        chunk_content = "\n---\n".join(parts)
        input_json = {
            "statement_id": input_data.statement_id,
            "statement_text": input_data.statement_text,
            "statement_type": input_data.statement_type,
            "temporal_type": input_data.temporal_type,
            "supporting_context": {
                "before_msgs": [
                    {"role": m["role"], "msg": m["msg"]} for m in before
                ],
                "after_msgs": [
                    {"role": m["role"], "msg": m["msg"]} for m in after
                ],
            },
            "speaker": input_data.speaker,
            "dialog_at": input_data.dialog_at or "",
            "valid_at": input_data.valid_at,
            "invalid_at": input_data.invalid_at,
            "has_unsolved_reference": input_data.has_unsolved_reference,
        }
        return self.prompts.triplet_extraction(
            statement=input_data.statement_text,
            chunk_content=chunk_content,
            json_schema=TripletExtractionResponse.model_json_schema(),
            predicate_instructions=PREDICATE_DEFINITIONS,
            language=language,
            ontology_types=None,
            speaker=input_data.speaker,
            input_json=input_json,
            has_unsolved_reference=input_data.has_unsolved_reference,
        )

    def _call_triplet_llm(self, prompt: str) -> Any:
        messages = [
            {"role": "system", "content": _TRIPLET_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]
        return self.model.call_structured(messages, TripletExtractionResponse)

    def _parse_triplets(
        self, raw_response: Any, input_data: _TripletInput, language: str
    ) -> TripletExtractionInfo:
        del input_data, language
        if not hasattr(raw_response, "triplets"):
            return TripletExtractionInfo()
        entities = [
            EntityData(
                id=uuid.uuid4().hex,
                entity_idx=entity.entity_idx,
                name=entity.name,
                type=entity.type,
                type_id=getattr(entity, "type_id", None),
                type_description=getattr(entity, "type_description", ""),
                description=entity.description,
                example="",
                aliases=[],
                is_explicit_memory=bool(
                    getattr(entity, "is_explicit_memory", False)
                ),
            )
            for entity in (raw_response.entities or [])
        ]
        triplets = [
            TripletData(
                id=uuid.uuid4().hex,
                subject_name=triplet.subject_name,
                subject_id=triplet.subject_id,
                predicate=triplet.predicate,
                predicate_id=triplet.predicate_id,
                predicate_surface=triplet.predicate_surface,
                predicate_description=getattr(triplet, "predicate_description", ""),
                object_name=triplet.object_name,
                object_id=triplet.object_id,
            )
            for triplet in raw_response.triplets
        ]
        triplets = [_flip_user_alias_direction(t) for t in triplets]
        return TripletExtractionInfo(entities=entities, triplets=triplets)

    # ── shared retry lifecycle (API ExtractionStep.run) ─────────────────

    def _run_critical_step(
        self,
        step_name: str,
        input_data: Any,
        *,
        render: Callable[[Any, str], str],
        call: Callable[[str], Any],
        parse: Callable[[Any, Any, str], Any],
        language: str,
    ) -> Any:
        last_error: Exception | None = None
        attempts = 3  # API max_retries=2
        for attempt in range(attempts):
            try:
                prompt = render(input_data, language)
                try:
                    raw_response = call(prompt)
                except Exception as exc:  # noqa: BLE001
                    if isinstance(exc, ExtractionFailed):
                        raise
                    if _is_structured_parse_error(exc):
                        raise ExtractionFailed(
                            f"{step_name} structured parse failed: {exc}",
                            alert=ExtractionAlert.structured_result_parse_failed(
                                detail=type(exc).__name__
                            ),
                        ) from exc
                    raise ExtractionFailed(
                        f"{step_name} model call failed: {exc}",
                        alert=ExtractionAlert.model_call_failed(
                            detail=type(exc).__name__
                        ),
                    ) from exc
                try:
                    return parse(raw_response, input_data, language)
                except Exception as exc:  # noqa: BLE001
                    if isinstance(exc, ExtractionFailed):
                        raise
                    raise ExtractionFailed(
                        f"{step_name} parse failed: {exc}",
                        alert=ExtractionAlert.structured_result_parse_failed(
                            detail=type(exc).__name__
                        ),
                    ) from exc
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                logger.warning(
                    "Step '%s' attempt %d/%d failed: %s",
                    step_name,
                    attempt + 1,
                    attempts,
                    exc,
                )
                if attempt < attempts - 1:
                    wait = 1.0 * (2**attempt)
                    logger.info("Step '%s' retrying in %.1fs", step_name, wait)
                    self.sleep(wait)
        assert last_error is not None
        raise last_error


@dataclass
class _StatementInput:
    chunk_id: str
    end_user_id: str
    target_content: str
    dialog_at: str
    supporting_context: dict[str, list[dict[str, str]]]


@dataclass
class _TripletInput:
    statement_id: str
    statement_text: str
    statement_type: str
    temporal_type: str
    supporting_context: dict[str, list[dict[str, str]]]
    speaker: str
    dialog_at: str
    valid_at: str
    invalid_at: str
    has_unsolved_reference: bool


def _supporting_context(dialog: DialogData) -> dict[str, list[dict[str, str]]]:
    payload = (dialog.metadata or {}).get("supporting_context")
    if payload is not None:
        return {
            "before_msgs": [
                {"role": m["role"], "msg": m["msg"]}
                for m in payload.get("before_msgs", [])
            ],
            "after_msgs": [
                {"role": m["role"], "msg": m["msg"]}
                for m in payload.get("after_msgs", [])
            ],
        }
    before: list[dict[str, str]] = []
    if dialog.content:
        before.append({"role": "context", "msg": dialog.content})
    return {"before_msgs": before, "after_msgs": []}


def _flip_user_alias_direction(triplet: TripletData) -> TripletData:
    if triplet.predicate_id != _ALIAS_OF_ID and triplet.predicate != _ALIAS_OF_NAME:
        return triplet
    subject_is_user = (triplet.subject_name or "").strip().lower() in _USER_PLACEHOLDER_NAMES
    object_is_user = (triplet.object_name or "").strip().lower() in _USER_PLACEHOLDER_NAMES
    if not (subject_is_user and not object_is_user):
        return triplet
    logger.info(
        "[TripletExtractionStep] reversing user-as-alias triplet: (%s)-[%s]->(%s)",
        triplet.subject_name,
        triplet.predicate,
        triplet.object_name,
    )
    return TripletData(
        id=triplet.id,
        subject_name=triplet.object_name,
        subject_id=triplet.object_id,
        predicate=triplet.predicate,
        predicate_id=triplet.predicate_id,
        predicate_surface=triplet.predicate_surface,
        predicate_description=triplet.predicate_description,
        object_name=triplet.subject_name,
        object_id=triplet.subject_id,
    )


__all__ = ["ExtractionFailed", "LlmGraphExtractor"]
