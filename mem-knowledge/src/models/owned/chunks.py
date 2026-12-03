"""PG 逻辑分块与待同步的搜索索引操作。"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import JSON, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ...infrastructure.database.manager import KnowledgeBase


class KnowledgeChunk(KnowledgeBase):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        Index("ix_knowledge_chunks_page", "document_id", "deleted", "sort_id", "chunk_id"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    chunk_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    knowledge_id: Mapped[uuid.UUID] = mapped_column(index=True)
    sort_id: Mapped[int] = mapped_column(BigInteger)
    # json 字符串可无损保存旧文档正文里的 NUL。
    content: Mapped[str] = mapped_column(JSON)
    meta: Mapped[dict[str, Any]] = mapped_column(JSONB)
    vector: Mapped[list[float] | None] = mapped_column(JSONB(none_as_null=True))
    revision: Mapped[int] = mapped_column(BigInteger)
    indexed_revision: Mapped[int | None] = mapped_column(BigInteger)
    deleted: Mapped[bool]
    updated_at: Mapped[datetime]


class ChunkWrite(KnowledgeBase):
    __tablename__ = "knowledge_chunk_writes"
    __table_args__ = (Index("ix_knowledge_chunk_writes_recovery", "status", "updated_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(String(24))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    updated_at: Mapped[datetime]
