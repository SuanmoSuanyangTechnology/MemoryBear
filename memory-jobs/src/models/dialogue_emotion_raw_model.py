"""Reference mapping of the API-owned dialogue_emotion_raw table."""

from sqlalchemy import Column, DateTime, String
from sqlalchemy.dialects.postgresql import UUID

from src.models.base import Base


class DialogueEmotionRaw(Base):
    __tablename__ = "dialogue_emotion_raw"

    id = Column(UUID(as_uuid=True), primary_key=True)
    dialogue_id = Column(String(255), nullable=False, unique=True)
    end_user_id = Column(UUID(as_uuid=True), nullable=False)
    created_at = Column(DateTime, nullable=False)
    emotion = Column(String(50), nullable=False)
