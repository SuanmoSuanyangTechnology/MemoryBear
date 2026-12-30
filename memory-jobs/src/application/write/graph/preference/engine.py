"""The normal write's preference side branch (API parity).

The API starts a preference task at the top of ``WritePipeline.run``, using
the target message and history snapshot taken before file summaries/pruning,
and awaits it after the main write. The branch has its own timeout and never
changes the main write's outcome.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import NAMESPACE_DNS, UUID, uuid5

from src.application.ports.shared.chat_model import ChatModel
from src.application.ports.write.preference import (
    PreferenceDisplayWriter,
    PreferenceDomainLookup,
    PreferenceOntologyLoader,
    PreferencePrompts,
    PreferenceStore,
)
from src.application.write.graph.preference.gating import (
    resolve_effective_preference_domain,
)
from src.application.write.graph.preference.models import PreferenceProcessorResult
from src.application.write.graph.preference.processor import PreferenceProcessor
from src.application.write.graph.preference.prompt_runner import (
    PreferencePromptRunner,
)
from src.domain.shared.clock import utc_now_naive

logger = logging.getLogger(__name__)

_ENGINE_EVENT_NAMESPACE = uuid5(NAMESPACE_DNS, "memory-bear.engine-display.events")


@dataclass(frozen=True, slots=True)
class _PreferenceDisplayEvent:
    operation_id: UUID
    details: dict[str, int]
    occurred_at: datetime


def build_preference_snapshot(
    *,
    target_message: Mapping[str, Any],
    context_before: Sequence[Mapping[str, Any]],
    message_seq: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Project the pre-pruning message window into the API snapshot shape."""
    target = {
        "memory_message_id": target_message.get("memory_message_id"),
        "role": target_message.get("role"),
        "content": str(target_message.get("content", "") or ""),
        "message_seq": target_message.get("message_seq", message_seq),
    }
    history = [
        {
            "role": item.get("role"),
            "content": str(item.get("content", "") or ""),
            "message_seq": item.get("message_seq"),
        }
        for item in context_before
        if isinstance(item, Mapping)
        and item.get("role") in {"user", "assistant"}
    ]
    return target, history


def _field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _as_count(value: Any) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def build_preference_display_event(
    memory_message_id: Any,
    result: Any,
) -> _PreferenceDisplayEvent | None:
    """Build the PREFERENCE display event; only a successful non-noop run emits."""
    if not memory_message_id or result is None:
        if not memory_message_id:
            logger.warning("[EngineDisplay] 偏好事件组装跳过: memory_message_id 为空")
        return None
    if _field(result, "status") != "success":
        return None

    added = _as_count(_field(result, "added_item_count"))
    updated = _as_count(_field(result, "updated_item_count"))
    deleted = _as_count(_field(result, "deleted_item_count"))
    if added <= 0 and updated <= 0 and deleted <= 0:
        return None

    return _PreferenceDisplayEvent(
        operation_id=uuid5(
            _ENGINE_EVENT_NAMESPACE,
            f"preference:{memory_message_id}",
        ),
        details={
            "added_item_count": added,
            "updated_item_count": updated,
            "deleted_item_count": deleted,
        },
        occurred_at=utc_now_naive(),
    )


class PreferenceEngine:
    """One unit's preference side branch, wired with the write's shared LLM."""

    def __init__(
        self,
        *,
        enabled: bool,
        workspace_id: str | None,
        custom_keywords: Sequence[str],
        end_user_id: str,
        llm_client: ChatModel,
        prompts: PreferencePrompts,
        ontology_loader: PreferenceOntologyLoader,
        store: PreferenceStore,
        display: PreferenceDisplayWriter,
        domain_lookup: PreferenceDomainLookup,
        tenant_id: str | None = None,
        gate_timeout_seconds: float = 3.0,
        write_timeout_seconds: float = 300.0,
    ) -> None:
        self.enabled = bool(enabled)
        self._tenant_id = tenant_id or None
        self._workspace_id = workspace_id or None
        self._custom_keywords = tuple(custom_keywords)
        self._end_user_id = end_user_id
        self._llm_client = llm_client
        self._prompts = prompts
        self._ontology_loader = ontology_loader
        self._store = store
        self._display = display
        self._domain_lookup = domain_lookup
        self.gate_timeout_seconds = float(gate_timeout_seconds)
        self.write_timeout_seconds = float(write_timeout_seconds)

    def resolve_domain(self, *, conversation_id: str, source: str) -> str | None:
        return resolve_effective_preference_domain(
            enabled=self.enabled,
            tenant_id=self._tenant_id,
            workspace_id=self._workspace_id,
            conversation_id=conversation_id,
            source=source,
            lookup=self._domain_lookup,
        )

    def execute(
        self,
        *,
        target_message: dict[str, Any],
        history_messages: list[dict[str, Any]],
        domain: str,
    ) -> PreferenceProcessorResult:
        ontology = self._ontology_loader.load(domain)
        runner = PreferencePromptRunner(self._llm_client, self._prompts, ontology)
        processor = PreferenceProcessor(
            ontology=ontology,
            runner=runner,
            store=self._store,
            end_user_id=self._end_user_id,
            custom_keywords=self._custom_keywords,
        )
        return processor.run(
            target_message=target_message,
            history_messages=history_messages,
        )

    def publish_display(
        self,
        *,
        memory_message_id: str,
        result: PreferenceProcessorResult,
    ) -> None:
        """Best-effort PREFERENCE display event, only after a success."""
        try:
            event = build_preference_display_event(memory_message_id, result)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "[EngineDisplay] 偏好事件组装失败: end_user_id=%s, error=%s",
                self._end_user_id,
                exc,
                exc_info=True,
            )
            return
        if event is None:
            return
        try:
            self._display.write(
                end_user_id=self._end_user_id,
                operation_id=event.operation_id,
                details=event.details,
                occurred_at=event.occurred_at,
            )
        except Exception as exc:  # noqa: BLE001 - display is best effort
            logger.error(
                "[EngineDisplay] 偏好事件写入失败: end_user_id=%s, error=%s",
                self._end_user_id,
                exc,
                exc_info=True,
            )


__all__ = [
    "PreferenceEngine",
    "build_preference_display_event",
    "build_preference_snapshot",
]