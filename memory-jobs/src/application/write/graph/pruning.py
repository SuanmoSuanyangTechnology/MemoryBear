"""Semantic message pruning for the normal graph write (API parity).

Ported from the API's ``data_preprocessing/pruning_service.py`` and
``data_preprocessing/data_pruning.py`` to a blocking worker:

* user messages are normalised (``processed_user_msg`` + topic entity hint);
* assistant messages are compressed to a short memory hint;
* ``pruned_content`` / ``topic_entity_hint`` are refreshed from and written
  back to PostgreSQL ``memory_messages`` when ``persist`` is true;
* the records emitted here feed the graph builder's ``AssistantOriginal`` /
  ``AssistantPruned`` / ``Conversation`` nodes and the ``UserSource`` subgraph.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NamedTuple, Protocol

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Message:
    """Minimal message view the pruner reads (role + msg)."""

    role: str
    msg: str


class AssistantPruningRecord(BaseModel):
    pair_id: str
    original_text: str
    pruned_text: str
    memory_type: str
    created_at: str


class AssistantPruningResponse(BaseModel):
    """LLM 对单个 User-Assistant 消息对的剪枝结果。

    - assistant_memory_hint: 从 Assistant 消息中提取的极短辅助摘要，无价值时为 "NULL"，
      Assistant 为空时为 null
    - assistant_memory_type: 摘要类型枚举，无价值时为 "NULL"，Assistant 为空时为 null
    - should_process_user_msg: 是否需要对 User 消息做规整，User 为空时为 null
    - processed_user_msg: 规整后的 User 消息文本，不需要处理时为 null
    - processed_user_topic_entity_hint: 规整后最应通过 embedding 连接的实体锚点，
      should_process_user_msg 非 true 时为 null
    """

    assistant_memory_hint: str | None = Field(
        default=None,
        description=(
            "从 Assistant 消息提取的记忆摘要，或 'NULL'，"
            "Assistant 为空时为 null"
        ),
    )
    assistant_memory_type: str | None = Field(
        default=None,
        description=(
            "comfort | suggestion | recommendation | warning | instruction | "
            "NULL，Assistant 为空时为 null"
        ),
    )
    should_process_user_msg: bool | None = Field(
        default=None,
        description="是否需要对 User 消息做规整，User 为空时为 null",
    )
    processed_user_msg: str | None = Field(
        default=None,
        description="规整后的 User 消息文本，不需要处理时为 null",
    )
    processed_user_topic_entity_hint: str | None = Field(
        default=None,
        description=(
            "规整后最应通过 embedding 连接的实体锚点，"
            "should_process_user_msg 非 true 时为 null"
        ),
    )


class PruningOutput(NamedTuple):
    response: AssistantPruningResponse
    source: str


class PruneResult(NamedTuple):
    pruned_content: str | None
    memory_type: str | None
    should_process_user_msg: bool | None
    processed_user_msg: str | None
    processed_user_topic_entity_hint: str | None
    source: str = "llm"


class PruningMessageStore(Protocol):
    """PG access for ``memory_messages.pruned_content`` refresh / write-back."""

    def batch_get_pruned_content(
        self,
        *,
        seqs: list[int],
        conversation_id: str,
        end_user_id: str,
        source: str,
    ) -> dict[int, dict[str, Any]]: ...

    def batch_update_pruned_content(
        self,
        *,
        updates: list[tuple[int, str, str | None]],
        conversation_id: str,
        end_user_id: str,
        source: str,
    ) -> None: ...


class SemanticPruner:
    """LLM + optional extract-pruning model for one (user, assistant) pair."""

    def __init__(
        self,
        *,
        pruning_enabled: bool,
        llm_client: Any,
        language: str,
        extract_pruning_client: Any | None = None,
    ) -> None:
        self._pruning_enabled = pruning_enabled
        self._llm_client = llm_client
        self._language = language
        self._extract_pruning_client = extract_pruning_client

    def normalize_messages(
        self,
        user_msg: _Message,
        asst_msg: _Message,
        *,
        llm_user_msg: _Message | None = None,
    ) -> PruningOutput:
        client = self._extract_pruning_client
        if (
            self._pruning_enabled
            and client is not None
            and client.is_available()
        ):
            try:
                model_result = client.predict(user_msg.msg, asst_msg.msg)
            except Exception as exc:  # noqa: BLE001 - fall back to the LLM prompt
                logger.warning(
                    "[ExtractPruning] fallback error=%s", type(exc).__name__
                )
            else:
                return PruningOutput(
                    AssistantPruningResponse(**model_result.model_dump()), "model"
                )

        result = self._extract_assistant_hint(
            llm_user_msg if llm_user_msg is not None else user_msg, asst_msg
        )
        return PruningOutput(result, "llm")

    def _extract_assistant_hint(
        self, user_msg: _Message, asst_msg: _Message
    ) -> AssistantPruningResponse:
        from src.prompts.loader import render_prompt

        dialog_text = json.dumps(
            {
                "msgs": [
                    {"role": "User", "msg": user_msg.msg},
                    {"role": "Assistant", "msg": asst_msg.msg},
                ]
            },
            ensure_ascii=False,
        )
        rendered = render_prompt(
            "extract_pruning", dialog_text=dialog_text, language=self._language
        )
        if not self._llm_client:
            raise RuntimeError("llm_client is not configured for pruning")
        messages = [
            {
                "role": "system",
                "content": "你是一个面向记忆存储的辅助信息提取器，只输出严格 JSON。",
            },
            {"role": "user", "content": rendered},
        ]
        max_retries = 3
        for attempt in range(max_retries):
            try:
                result = self._llm_client.call_structured(
                    messages, AssistantPruningResponse
                )
                if result is None:
                    raise ValueError("call_structured returned None")
                return result
            except Exception as exc:  # noqa: BLE001
                if attempt < max_retries - 1:
                    logger.warning(
                        "[pruning-llm] attempt %s failed, retrying: %s",
                        attempt + 1,
                        str(exc)[:100],
                    )
                    time.sleep(0.5 * (attempt + 1))
                else:
                    logger.warning(
                        "[pruning-llm] %s attempts failed, keeping original message",
                        max_retries,
                    )
                    return AssistantPruningResponse(
                        assistant_memory_hint=asst_msg.msg,
                        assistant_memory_type="NULL",
                    )
        return AssistantPruningResponse()  # pragma: no cover


def _next_assistant_content(messages: Sequence[Mapping[str, Any]], i: int) -> str:
    if i + 1 < len(messages) and messages[i + 1].get("role") == "assistant":
        return str(messages[i + 1].get("content", ""))
    return ""


def _prev_user_content(messages: Sequence[Mapping[str, Any]], i: int) -> str:
    if i - 1 >= 0 and messages[i - 1].get("role") == "user":
        return str(messages[i - 1].get("content", ""))
    return ""


def _call_llm_prune(
    pruner: SemanticPruner, *, content: str, user_content: str
) -> PruneResult:
    user_msg = _Message(role="user", msg=user_content)
    llm_user_msg = _Message(
        role="user", msg=user_content if user_content else "[context]"
    )
    asst_msg = _Message(role="assistant", msg=content)
    output = pruner.normalize_messages(
        user_msg, asst_msg, llm_user_msg=llm_user_msg
    )
    result = output.response
    pruned = "" if result.assistant_memory_hint == "NULL" else result.assistant_memory_hint
    return PruneResult(
        pruned_content=pruned,
        memory_type=result.assistant_memory_type,
        should_process_user_msg=result.should_process_user_msg,
        processed_user_msg=result.processed_user_msg,
        processed_user_topic_entity_hint=result.processed_user_topic_entity_hint,
        source=output.source,
    )


def _refresh_pruned_content(
    messages: list[dict[str, Any]],
    *,
    conversation_id: str,
    end_user_id: str,
    source: str,
    store: PruningMessageStore | None,
) -> None:
    null_seqs = [
        m.get("message_seq")
        for m in messages
        if m.get("pruned_content") is None and m.get("message_seq")
    ]
    if not null_seqs or store is None:
        return
    try:
        fresh = store.batch_get_pruned_content(
            seqs=null_seqs,
            conversation_id=conversation_id,
            end_user_id=end_user_id,
            source=source,
        )
        for msg in messages:
            seq = msg.get("message_seq")
            if msg.get("pruned_content") is None and seq in fresh:
                data = fresh[seq]
                msg["pruned_content"] = data["pruned_content"]
                msg["topic_entity_hint"] = data.get("topic_entity_hint")
    except Exception as exc:  # noqa: BLE001 - refresh failure must not fail the write
        logger.warning("[pruning] DB refresh failed: %s", exc, exc_info=True)


def _batch_write_db(
    updates: list[tuple[int, str, str | None]],
    *,
    conversation_id: str,
    end_user_id: str,
    source: str,
    store: PruningMessageStore | None,
) -> None:
    if not updates or store is None:
        return
    try:
        store.batch_update_pruned_content(
            updates=updates,
            conversation_id=conversation_id,
            end_user_id=end_user_id,
            source=source,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[pruning] DB batch write failed: %s", exc, exc_info=True)


def prune_messages(
    *,
    messages: list[dict[str, Any]],
    pruning_enabled: bool,
    llm_client: Any,
    end_user_id: str,
    conversation_id: str = "",
    source: str = "",
    language: str = "zh",
    persist: bool = True,
    store: PruningMessageStore | None = None,
    extract_pruning_client: Any | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Prune the sliding-window messages, returning ``(messages, records)``."""

    pruning_records: list[dict[str, Any]] = []
    if not messages:
        return [], pruning_records
    if not pruning_enabled:
        return list(messages), pruning_records

    if persist:
        _refresh_pruned_content(
            messages,
            conversation_id=conversation_id,
            end_user_id=end_user_id,
            source=source,
            store=store,
        )

    result: list[dict[str, Any] | None] = [None] * len(messages)
    prune_tasks: list[tuple[int, str, dict[str, Any]]] = []
    db_updates: list[tuple[int, str, str | None]] = []
    pruner = SemanticPruner(
        pruning_enabled=pruning_enabled,
        llm_client=llm_client,
        language=language,
        extract_pruning_client=extract_pruning_client,
    )

    for i, msg in enumerate(messages):
        role = msg.get("role", "")
        seq = msg.get("message_seq", 0)
        content = msg.get("content", "")
        if persist and msg.get("pruned_content") is not None:
            result[i] = {**msg, "content": msg["pruned_content"]}
            pruning_records.append(
                {
                    "conversation_id": conversation_id,
                    "message_seq": seq,
                    "source": "db",
                    "type": f"{role}_pruning",
                    "input": {"msgs": [{"role": role.title(), "msg": content}]},
                    "output": {
                        "pruned_content": msg["pruned_content"],
                        "topic_entity_hint": msg.get("topic_entity_hint"),
                    },
                }
            )
            continue

        if role == "user":
            pair = _next_assistant_content(messages, i)
            prune_tasks.append(
                (
                    i,
                    "user",
                    {
                        "content": pair,
                        "user_content": content,
                    },
                )
            )
        elif role == "assistant":
            prune_tasks.append(
                (
                    i,
                    "assistant",
                    {"content": content, "user_content": _prev_user_content(messages, i)},
                )
            )
        else:
            result[i] = msg

    def _run_prune(kwargs: dict[str, Any]) -> PruneResult | BaseException:
        try:
            return _call_llm_prune(pruner, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - mirror gather(return_exceptions)
            return exc

    llm_results: list[PruneResult | BaseException] = []
    if prune_tasks:
        # API parity: all messages in the window are pruned concurrently.
        with ThreadPoolExecutor(
            max_workers=len(prune_tasks), thread_name_prefix="graph-pruning"
        ) as executor:
            futures = [
                executor.submit(_run_prune, kwargs)
                for _idx, _role_type, kwargs in prune_tasks
            ]
            llm_results = [future.result() for future in futures]

    for (idx, role_type, _), llm_result in zip(
        prune_tasks, llm_results, strict=False
    ):
        msg = messages[idx]
        seq = msg.get("message_seq", 0)
        content = msg.get("content", "")
        if isinstance(llm_result, BaseException):
            logger.warning(
                "[pruning] %s failed, truncating fallback: seq=%s, err=%s",
                role_type,
                seq,
                llm_result,
            )
            fallback = content[:500]
            result[idx] = {**msg, "content": fallback}
            db_updates.append((seq, fallback, None))
        elif role_type == "user":
            pr = llm_result
            if (
                pr.should_process_user_msg
                and pr.processed_user_msg
                and pr.processed_user_msg.strip()
            ):
                result[idx] = {**msg, "content": pr.processed_user_msg}
                db_updates.append(
                    (seq, pr.processed_user_msg, pr.processed_user_topic_entity_hint)
                )
            else:
                result[idx] = msg
                db_updates.append((seq, content, None))
            pruning_records.append(
                {
                    "conversation_id": conversation_id,
                    "message_seq": seq,
                    "source": pr.source,
                    "type": "user_pruning",
                    "input": {
                        "msgs": [
                            {"role": "User", "msg": content},
                            {
                                "role": "Assistant",
                                "msg": _next_assistant_content(messages, idx),
                            },
                        ]
                    },
                    "output": {
                        "should_process_user_msg": pr.should_process_user_msg,
                        "processed_user_msg": pr.processed_user_msg,
                        "processed_user_topic_entity_hint": pr.processed_user_topic_entity_hint,
                    },
                }
            )
        elif role_type == "assistant":
            pr = llm_result
            to_write = pr.pruned_content if pr.pruned_content else content
            result[idx] = {**msg, "content": to_write}
            db_updates.append((seq, to_write, None))
            pruning_records.append(
                {
                    "conversation_id": conversation_id,
                    "message_seq": seq,
                    "source": pr.source,
                    "type": "assistant_pruning",
                    "input": {
                        "msgs": [
                            {
                                "role": "User",
                                "msg": _prev_user_content(messages, idx),
                            },
                            {"role": "Assistant", "msg": content},
                        ]
                    },
                    "output": {
                        "assistant_memory_hint": pr.pruned_content,
                        "assistant_memory_type": pr.memory_type,
                    },
                }
            )

    if persist:
        _batch_write_db(
            db_updates,
            conversation_id=conversation_id,
            end_user_id=end_user_id,
            source=source,
            store=store,
        )

    return [m for m in result if m is not None], pruning_records


def convert_pruning_records(
    raw_records: list[Mapping[str, Any]],
    end_user_id: str = "",
    source: str = "",
) -> list[dict[str, Any]]:
    """Convert pruning records to the graph builder's assistant-pruning shape."""

    result: list[dict[str, Any]] = []
    now = datetime.now(UTC).isoformat()
    for idx, record in enumerate(raw_records):
        if record.get("type") != "assistant_pruning":
            continue
        conv_id = record.get("conversation_id", "")
        seq = record.get("message_seq", 0)
        if conv_id and seq:
            pair_id = f"{conv_id}_{seq}"
        elif end_user_id and source and seq:
            pair_id = f"{end_user_id}_{source}_{seq}"
        else:
            pair_id = f"orphan_{uuid.uuid4().hex[:8]}_{idx}"
        msgs = record.get("input", {}).get("msgs", [])
        assistant_msg = msgs[-1] if msgs else {}
        original_text = assistant_msg.get("msg", "")
        prune_result = record.get("output") or record.get("gold") or {}
        pruned_text = prune_result.get("assistant_memory_hint", "")
        memory_type = prune_result.get("assistant_memory_type", "NULL")
        result.append(
            {
                "pair_id": pair_id,
                "original_text": original_text,
                "pruned_text": pruned_text or "NULL",
                "memory_type": memory_type or "NULL",
                "created_at": now,
            }
        )
    return result


__all__ = [
    "AssistantPruningRecord",
    "AssistantPruningResponse",
    "PruneResult",
    "PruningMessageStore",
    "SemanticPruner",
    "convert_pruning_records",
    "prune_messages",
]