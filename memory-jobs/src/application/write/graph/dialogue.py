"""Dialog / chunk construction for the normal graph write (API parity).

Ported from ``get_dialogs.get_chunked_dialogs``, ``DialogueChunker`` and the
API's message models. Every chunk is ``"<role>: <content>"``; a message longer
than the strategy's ``chunk_size`` is split by chonkie into sub-chunks that
keep the same speaker.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from src.application.write.dialogue_ids import build_dialogue_id
from src.domain.shared.clock import utc_now_naive

logger = logging.getLogger(__name__)

#: API parity: API ``get_chunker_config`` default configs.
_DEFAULT_CHUNKER_CONFIGS: dict[str, dict[str, Any]] = {
    "RecursiveChunker": {
        "chunker_strategy": "RecursiveChunker",
        "embedding_model": "BAAI/bge-m3",
        "chunk_size": 512,
        "min_characters_per_chunk": 50,
    },
    "TokenChunker": {
        "chunker_strategy": "TokenChunker",
        "embedding_model": "BAAI/bge-m3",
        "chunk_size": 512,
    },
    "SentenceChunker": {
        "chunker_strategy": "SentenceChunker",
        "embedding_model": "BAAI/bge-m3",
        "chunk_size": 512,
    },
}

VALID_CHUNKER_STRATEGIES = frozenset(_DEFAULT_CHUNKER_CONFIGS)


@dataclass
class ConversationMessage:
    role: str
    msg: str
    dialog_at: str | None = None
    files: list[Any] = field(default_factory=list)


@dataclass
class ConversationContext:
    msgs: list[ConversationMessage]

    @property
    def content(self) -> str:
        return "\n".join(f"{msg.role}: {msg.msg}" for msg in self.msgs)


@dataclass
class ChunkData:
    id: str
    content: str
    speaker: str | None
    dialog_at: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    files: list[Any] = field(default_factory=list)
    statements: list[Any] = field(default_factory=list)
    chunk_embedding: list[float] | None = None


@dataclass
class EntityData:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    entity_idx: int = 0
    name: str = ""
    name_embedding: list[float] | None = None
    type: str = ""
    type_id: int | None = None
    type_description: str = ""
    description: str = ""
    example: str = ""
    aliases: list[str] = field(default_factory=list)
    is_explicit_memory: bool = False


@dataclass
class TripletData:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    statement_id: str | None = None
    subject_name: str = ""
    subject_id: int = 0
    predicate: str = ""
    predicate_id: int | None = None
    predicate_surface: str = ""
    predicate_description: str = ""
    object_name: str = ""
    object_id: int = 0
    value: str | None = None


@dataclass
class TripletExtractionInfo:
    entities: list[EntityData] = field(default_factory=list)
    triplets: list[TripletData] = field(default_factory=list)


@dataclass
class TemporalValidityRange:
    valid_at: str | None = None
    invalid_at: str | None = None


@dataclass
class StatementData:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    chunk_id: str = ""
    end_user_id: str | None = None
    statement: str = ""
    speaker: str | None = None
    statement_embedding: list[float] | None = None
    stmt_type: str = "FACT"
    temporal_info: str = "ATEMPORAL"
    temporal_validity: TemporalValidityRange = field(
        default_factory=TemporalValidityRange
    )
    connect_strength: str | None = None
    triplet_extraction_info: TripletExtractionInfo | None = None
    emotion_type: str | None = None
    emotion_intensity: float | None = None
    emotion_keywords: list[str] = field(default_factory=list)
    emotion_subject: str | None = None
    emotion_target: str | None = None
    has_unsolved_reference: bool = False
    has_emotional_state: bool = False
    is_permanent: bool = False
    dialog_at: str | None = None
    #: Carried for the API's graph builder fields that are not part of Statement.
    relevence_info: str = "RELEVANT"


@dataclass
class DialogData:
    id: str
    end_user_id: str
    ref_id: str
    created_at: datetime
    context: ConversationContext
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    metadata: dict[str, Any] = field(default_factory=dict)
    chunks: list[ChunkData] = field(default_factory=list)
    config_id: str | None = None
    dialog_embedding: list[float] | None = None

    @property
    def content(self) -> str:
        return self.context.content


def get_chunker_config(chunker_strategy: str) -> dict[str, Any]:
    config = _DEFAULT_CHUNKER_CONFIGS.get(chunker_strategy)
    if config is None:
        raise ValueError(f"Chunker '{chunker_strategy}' not found")
    return config


class DialogueChunker:
    """API parity port of ``ChunkerClient.generate_chunks``."""

    def __init__(self, chunker_strategy: str = "RecursiveChunker") -> None:
        if chunker_strategy not in VALID_CHUNKER_STRATEGIES:
            raise ValueError(
                f"Invalid chunker_strategy: '{chunker_strategy}'. "
                f"Must be one of {sorted(VALID_CHUNKER_STRATEGIES)}"
            )
        config = get_chunker_config(chunker_strategy)
        self.chunker_strategy = chunker_strategy
        self.chunk_size = int(config.get("chunk_size") or 0)
        os.environ["TOKENIZERS_PARALLELISM"] = "false"
        from chonkie import (
            RecursiveChunker,
            RecursiveRules,
            SentenceChunker,
            TokenChunker,
        )

        if chunker_strategy == "TokenChunker":
            self.chunker = TokenChunker(
                tokenizer="character",
                chunk_size=self.chunk_size,
                chunk_overlap=0,
            )
        elif chunker_strategy == "RecursiveChunker":
            self.chunker = RecursiveChunker(
                rules=RecursiveRules(),
                min_characters_per_chunk=int(config.get("min_characters_per_chunk") or 50),
                chunk_size=self.chunk_size,
            )
        else:
            self.chunker = SentenceChunker(
                chunk_size=self.chunk_size,
                chunk_overlap=0,
                min_sentences_per_chunk=1,
                min_characters_per_sentence=12,
                delim=[".", "!", "?", "\n"],
                include_delim="prev",
            )

    def process_dialogue(self, dialogue: DialogData) -> list[ChunkData]:
        if not dialogue.context or not dialogue.context.msgs:
            raise ValueError(
                f"Dialogue {dialogue.ref_id} has no messages to chunk. "
                f"Context: {dialogue.context is not None}, "
                f"Messages: {len(dialogue.context.msgs) if dialogue.context else 0}"
            )
        dialogue.chunks = []
        for msg_idx, msg in enumerate(dialogue.context.msgs):
            if not hasattr(msg, "role") or not hasattr(msg, "msg"):
                raise ValueError(
                    f"Message {msg_idx} in dialogue {dialogue.ref_id} "
                    "missing 'role' or 'msg' attribute"
                )
            msg_content = msg.msg.strip()
            if not msg_content:
                continue
            if len(msg_content) > self.chunk_size:
                try:
                    sub_chunks = list(self.chunker(msg_content))
                except Exception as exc:
                    raise ValueError(
                        f"Failed to chunk long message {msg_idx} in dialogue "
                        f"{dialogue.ref_id}: {exc}"
                    ) from exc
                for idx, sub_chunk in enumerate(sub_chunks):
                    sub_chunk_text = (
                        sub_chunk.text if hasattr(sub_chunk, "text") else str(sub_chunk)
                    )
                    sub_chunk_text = sub_chunk_text.strip()
                    if not sub_chunk_text:
                        continue
                    chunk = ChunkData(
                        id=uuid.uuid4().hex,
                        content=f"{msg.role}: {sub_chunk_text}",
                        speaker=msg.role,
                        dialog_at=msg.dialog_at,
                        metadata={
                            "message_index": msg_idx,
                            "message_role": msg.role,
                            "sub_chunk_index": idx,
                            "total_sub_chunks": len(sub_chunks),
                            "chunker_strategy": self.chunker_strategy,
                        },
                        files=list(msg.files),
                    )
                    dialogue.chunks.append(chunk)
            else:
                chunk = ChunkData(
                    id=uuid.uuid4().hex,
                    content=f"{msg.role}: {msg_content}",
                    speaker=msg.role,
                    dialog_at=msg.dialog_at,
                    metadata={
                        "message_index": msg_idx,
                        "message_role": msg.role,
                        "chunker_strategy": self.chunker_strategy,
                    },
                    files=list(msg.files),
                )
                dialogue.chunks.append(chunk)

        if not dialogue.chunks:
            raise ValueError(
                f"No valid chunks generated for dialogue {dialogue.ref_id}. "
                f"All messages were empty or whitespace-only. "
                f"Messages count: {len(dialogue.context.msgs)}"
            )
        return dialogue.chunks


def get_chunked_dialogs(
    *,
    chunker_strategy: str = "RecursiveChunker",
    end_user_id: str = "group_1",
    messages: Sequence[dict[str, Any]] | None = None,
    ref_id: str = "",
    config_id: str | None = None,
    workspace_id: Any = None,
    context_before: Sequence[dict[str, Any]] | None = None,
    context_after: Sequence[dict[str, Any]] | None = None,
    conversation_id: str = "",
    message_seq: int = 0,
    source: str = "",
    dialogue_id_suffix: str = "",
    now: Callable[[], datetime] = utc_now_naive,
) -> list[DialogData]:
    del workspace_id  # kept for signature parity
    if not messages or not isinstance(messages, (list, tuple)) or len(messages) == 0:
        raise ValueError("messages parameter must be a non-empty list")

    conversation_messages: list[ConversationMessage] = []
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict) or "role" not in msg or "content" not in msg:
            raise ValueError(
                f"Message {idx} format error: must contain 'role' and 'content' fields"
            )
        role = msg["role"]
        content = msg["content"]
        if role not in ("user", "assistant"):
            raise ValueError(
                f"Message {idx} role must be 'user' or 'assistant', got: {role}"
            )
        text = content.strip() if content and content.strip() else ""
        conversation_messages.append(
            ConversationMessage(
                role=role,
                msg=text,
                dialog_at=msg.get("dialog_at"),
                files=list(msg.get("file_content", []) or []),
            )
        )
    if not conversation_messages:
        raise ValueError("Message list cannot be empty after filtering")

    context = ConversationContext(msgs=conversation_messages)
    kwargs: dict[str, Any] = dict(
        context=context,
        ref_id=ref_id,
        end_user_id=end_user_id,
        config_id=config_id,
        created_at=now(),
    )
    if conversation_id or source:
        dialog_id = build_dialogue_id(conversation_id, message_seq, source, end_user_id)
        if dialogue_id_suffix:
            dialog_id = f"{dialog_id}#{dialogue_id_suffix}"
        kwargs["id"] = dialog_id
    else:
        kwargs["id"] = uuid.uuid4().hex
    dialog_data = DialogData(**kwargs)

    DialogueChunker(chunker_strategy).process_dialogue(dialog_data)

    if context_before or context_after:
        dialog_data.metadata["supporting_context"] = {
            "before_msgs": [
                {"role": msg["role"], "msg": msg["content"]}
                for msg in (context_before or [])
            ],
            "after_msgs": [
                {"role": msg["role"], "msg": msg["content"]}
                for msg in (context_after or [])
            ],
        }
    else:
        dialog_data.metadata["supporting_context"] = {
            "before_msgs": [],
            "after_msgs": [],
        }
    return [dialog_data]


__all__ = [
    "ChunkData",
    "ConversationContext",
    "ConversationMessage",
    "DialogData",
    "DialogueChunker",
    "EntityData",
    "StatementData",
    "TemporalValidityRange",
    "TripletData",
    "TripletExtractionInfo",
    "get_chunker_config",
    "get_chunked_dialogs",
]