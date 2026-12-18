"""Ports of the graph-write unit (``memory_jobs.write.graph``).

The unit is one message's extraction → Neo4j commit → projection events. Its
payload is the API's ``push_write_task`` shape, kept field-for-field so a
producer can switch the task name without reshaping anything:

``end_user_id`` / ``target_message`` / ``context_before`` / ``context_after`` /
``config_id`` / ``workspace_id`` / ``conversation_id`` / ``message_seq`` /
``language`` / ``dispatch_at`` / ``skip_cursor_advance`` / ``source``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from src.domain.write_alerts import ExtractionAlert


class WriteGraphRejected(ValueError):
    """The payload cannot describe a write (bad role, empty content, missing id).

    Deterministic: retrying the same unit would fail the same way, so the worker
    must not spend retries on it — mirroring the API's validation branch, which
    answers ``INVALID_PARAMETER`` instead of ``INTERNAL_ERROR``.
    """


def _message(value: Any, *, where: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise WriteGraphRejected(f"{where} must be a mapping")
    role = value.get("role")
    if not isinstance(role, str) or not role.strip():
        raise WriteGraphRejected(f"{where}.role is required")
    return {key: item for key, item in value.items()}


@dataclass(frozen=True, slots=True)
class WriteGraphPayload:
    """One admitted graph-write unit, validated at the boundary."""

    end_user_id: str
    target_message: Mapping[str, Any]
    config_id: str
    workspace_id: str = ""
    context_before: tuple[Mapping[str, Any], ...] = ()
    context_after: tuple[Mapping[str, Any], ...] = ()
    conversation_id: str = ""
    message_seq: int = 0
    language: str = "zh"
    dispatch_at: str = ""
    skip_cursor_advance: bool = False
    source: str = ""

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> WriteGraphPayload:
        end_user_id = payload.get("end_user_id")
        if not isinstance(end_user_id, str) or not end_user_id.strip():
            raise WriteGraphRejected("end_user_id is required")

        target = _message(payload.get("target_message"), where="target_message")
        if not str(target.get("content") or "").strip():
            # An empty target would extract nothing and still write a Dialogue.
            raise WriteGraphRejected("target_message.content is empty")

        before = payload.get("context_before") or ()
        after = payload.get("context_after") or ()
        if isinstance(before, (str, bytes)) or isinstance(after, (str, bytes)):
            raise WriteGraphRejected("context windows must be sequences")

        try:
            message_seq = int(payload.get("message_seq") or 0)
        except (TypeError, ValueError) as exc:
            raise WriteGraphRejected("message_seq must be an integer") from exc

        return cls(
            end_user_id=end_user_id,
            target_message=target,
            config_id=str(payload.get("config_id") or ""),
            workspace_id=str(payload.get("workspace_id") or ""),
            context_before=tuple(
                _message(item, where="context_before[]") for item in before
            ),
            context_after=tuple(
                _message(item, where="context_after[]") for item in after
            ),
            conversation_id=str(payload.get("conversation_id") or ""),
            message_seq=message_seq,
            language=str(payload.get("language") or "zh"),
            dispatch_at=str(payload.get("dispatch_at") or ""),
            skip_cursor_advance=bool(payload.get("skip_cursor_advance")),
            source=str(payload.get("source") or ""),
        )


@dataclass(frozen=True, slots=True)
class WriteGraphResult:
    """What one graph-write unit produced, shaped for the task result."""

    status: str
    dialogue_id: str | None = None
    statement_count: int = 0
    entity_count: int = 0
    relationship_count: int = 0
    #: Set when the write committed but a non-fatal branch degraded (embedding).
    degraded_error: str | None = None
    #: The same degradation in the notification center's vocabulary, so the
    #: composition root can report it without parsing ``degraded_error``.
    degraded_alert: ExtractionAlert | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)


class ExecuteGraphWrite(Protocol):
    """Run one validated graph-write unit."""

    def execute(
        self, payload: WriteGraphPayload, *, attempt_token: str
    ) -> WriteGraphResult: ...


@dataclass(frozen=True, slots=True)
class ExtractedUnit:
    """What one target message contributes to the graph, before ids are assigned.

    The extractor works in content terms only (statements, the entities they
    mention, the relations between them); the pipeline turns it into node and
    edge values with stable ids and a run id.
    """

    statements: tuple[Mapping[str, Any], ...] = ()
    entities: tuple[Mapping[str, Any], ...] = ()
    relations: tuple[Mapping[str, Any], ...] = ()
    #: Set when extraction succeeded but a sub-branch degraded (e.g. embedding).
    degraded_error: str | None = None


class GraphExtractionPrompts(Protocol):
    """Render the three prompts the extraction steps send to the model.

    Kept as a port because the prompts are an application artifact while their
    rendering is Jinja; the adapter lives in infrastructure and the text stays
    in the template files.
    """

    def statement_extraction(
        self,
        *,
        chunk_content: str,
        definitions: Mapping[str, Any],
        json_schema: Mapping[str, Any],
        granularity: int | None = None,
        include_dialogue_context: bool = False,
        dialogue_content: str | None = None,
        max_dialogue_chars: int | None = None,
        language: str = "zh",
        input_json: Mapping[str, Any] | None = None,
    ) -> str: ...

    def triplet_extraction(
        self,
        *,
        statement: str,
        chunk_content: str | None = None,
        json_schema: Mapping[str, Any] | None = None,
        predicate_instructions: Mapping[str, Any] | None = None,
        language: str = "zh",
        ontology_types: Any = None,
        speaker: str | None = None,
        input_json: Mapping[str, Any] | None = None,
        has_unsolved_reference: bool = False,
    ) -> str: ...

    def statement_classification(
        self, *, statement_text: str, language: str
    ) -> str: ...

    def memory_summary(
        self, *, chunk_texts: str, max_words: int, language: str
    ) -> str: ...


class GenerateSummary(Protocol):
    """Summarise one chunk into an episodic memory node.

    Returns ``None`` when the chunk yields nothing worth storing — an empty
    chunk, or a summary the model could not produce — which is a skipped node,
    not a failed write.
    """

    def summarize(
        self,
        *,
        dialogue_id: str,
        chunk_id: str,
        content: str,
        end_user_id: str,
        run_id: str,
        config_id: str,
        language: str,
        ref_id: str = "",
    ) -> Any: ...


class ExtractGraph(Protocol):
    """Turn one pruned dialogue into statements, entities and relations."""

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
        dialog_at: Any = None,
    ) -> ExtractedUnit: ...


class FetchDialogueEmotions(Protocol):
    """Read the emotion values the fast path already stored, in one batch."""

    def fetch(self, *, end_user_id: str, dialogue_ids: Sequence[str]) -> Any: ...


class BackfillStatementEmotions(Protocol):
    """Fill the emotions of statements the fast path could not reach."""

    def backfill(
        self,
        *,
        end_user_id: str,
        dialogue_id: str,
        emotion: object,
        emotion_score: object,
    ) -> int: ...


class GenerateGraphEmbeddings(Protocol):
    """Attach the vectors retrieval searches; return a reason on degradation."""

    def apply(self, command: Any) -> str | None: ...


class GraphStore(Protocol):
    """Commit the extracted graph, then the summaries derived from it."""

    def write_graph(self, command: Any) -> Any: ...

    def write_summaries(self, summaries: Sequence[Any]) -> Any: ...


class PublishNodeEvent(Protocol):
    """Queue one projection event for a node the commit actually changed."""

    def __call__(self, label: str, node_id: str, operation: str) -> None: ...


class PublishNodeEvents(Protocol):
    """Queue projection events for a commit in one atomic outbox batch.

    API parity: ``WriteRouter._enqueue_graph_result`` enqueues every changed
    node of a graph/summary commit through a single ``enqueue_events`` call, so
    a failure persists no event and a success persists all of them.
    """

    def __call__(self, events: Sequence[tuple[str, str, str]]) -> None: ...


__all__ = [
    "ExecuteGraphWrite",
    "ExtractGraph",
    "ExtractedUnit",
    "GraphStore",
    "PublishNodeEvent",
    "PublishNodeEvents",
    "WriteGraphPayload",
    "WriteGraphRejected",
    "WriteGraphResult",
]
