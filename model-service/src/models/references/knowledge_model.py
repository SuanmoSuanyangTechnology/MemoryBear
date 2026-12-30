"""Read-only knowledge base model references used by deletion guards."""

from __future__ import annotations

from sqlalchemy import Column, String
from sqlalchemy.dialects.postgresql import UUID

from ..base import ReadOnlyBase


class Knowledge(ReadOnlyBase):
    __tablename__ = "knowledges"

    id = Column(UUID(as_uuid=True), primary_key=True)
    name = Column(String, nullable=False)
    llm_id = Column(UUID(as_uuid=True), nullable=True)
    embedding_id = Column(UUID(as_uuid=True), nullable=True)
    reranker_id = Column(UUID(as_uuid=True), nullable=True)
    image2text_id = Column(UUID(as_uuid=True), nullable=True)
    audio2text_id = Column(UUID(as_uuid=True), nullable=True)
    video2text_id = Column(UUID(as_uuid=True), nullable=True)


__all__ = ["Knowledge"]
