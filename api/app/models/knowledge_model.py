import datetime
import uuid
import enum
from sqlalchemy import Column, Index, Integer, String, JSON, DateTime, ForeignKey, CheckConstraint
from sqlalchemy.dialects.postgresql import UUID
from app.db import Base
from app.core.utils.datetime_utils import utcnow_naive
from app.core.rag.parser_config import build_default_knowledge_parser_config
from sqlalchemy.orm import relationship


class KnowledgeType(enum.StrEnum):
    General = "General"
    Web = "Web"
    ThirdParty = "Third-party"
    FOLDER = "Folder"


class ParserType(enum.StrEnum):
    NAIVE = "naive"
    QA = "qa"
    MANUAL = "manual"
    TABLE = "table"
    PRESENTATION = "presentation"
    LAWS = "laws"
    PAPER = "paper"
    RESUME = "resume"
    BOOK = "book"
    ONE = "one"
    AUDIO = "audio"
    EMAIL = "email"
    TAG = "tag"
    KG = "knowledge_graph"


class PermissionType(enum.StrEnum):
    Private = "Private"
    Share = "Share"
    Memory = "Memory"


class Knowledge(Base):
    __tablename__ = "knowledges"
    __table_args__ = (
        CheckConstraint(
            "type IS NOT NULL AND ((type = 'Folder' AND source IS NULL) OR "
            "(source IS NOT NULL AND ((type = 'General' AND source = 'space') OR "
            "(type = 'Web' AND source = 'website') OR "
            "(type = 'Third-party' AND source = 'third_party'))))",
            name="ck_knowledges_source_type",
        ),
        CheckConstraint(
            "type IS NOT NULL AND ((type = 'Folder' AND index_strategy IS NULL) OR "
            "(type <> 'Folder' AND index_strategy IS NOT NULL "
            "AND index_strategy IN ('rag', 'wiki', 'rag_wiki')))",
            name="ck_knowledges_index_strategy",
        ),
        # Dashboard counters filter top-level active KBs per workspace and created_at.
        Index(
            "ix_knowledges_workspace_status_parent_created",
            "workspace_id",
            "status",
            "parent_id",
            "created_at",
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    external_id = Column(String(36), nullable=True, index=True, unique=False,
                         comment="user-defined external identifier, workspace-unique")
    workspace_id = Column(UUID(as_uuid=True), nullable=False, comment="workspaces.id")
    created_by = Column(UUID(as_uuid=True), ForeignKey('users.id'), nullable=False, comment="users.id")
    parent_id = Column(UUID(as_uuid=True), nullable=True, default=None, comment="parent folder id when type is Folder")
    name = Column(String, index=True, nullable=False, comment="KB name")
    description = Column(String, comment="KB description")
    avatar = Column(String, comment="avatar url")
    type = Column(String, default="General", comment="Type:General|Web|Third-party|Folder")
    source = Column(String(16), nullable=True, comment="来源；Folder 为空，存储 type 保持不变")
    index_strategy = Column(String(16), nullable=True, comment="索引策略；Folder 为空")
    permission_id = Column(String, default="Private", comment="permission ID:Private|Share|Memory")
    embedding_id = Column(UUID(as_uuid=True), ForeignKey('model_configs.id', ondelete="SET NULL"), nullable=True,
                          comment="default embedding model ID")
    reranker_id = Column(UUID(as_uuid=True), ForeignKey('model_configs.id', ondelete="SET NULL"), nullable=True,
                         comment="default reranker model ID")
    llm_id = Column(UUID(as_uuid=True), ForeignKey('model_configs.id', ondelete="SET NULL"), nullable=True,
                    comment="default llm model ID")
    image2text_id = Column(UUID(as_uuid=True), ForeignKey('model_configs.id', ondelete="SET NULL"), nullable=True,
                           comment="default image2text model ID")
    audio2text_id = Column(
        UUID(as_uuid=True),
        ForeignKey(
            "model_configs.id",
            name="knowledges_audio2text_id_fkey",
            ondelete="SET NULL",
        ),
        nullable=True,
        comment="audio transcription model ID",
    )
    video2text_id = Column(
        UUID(as_uuid=True),
        ForeignKey(
            "model_configs.id",
            name="knowledges_video2text_id_fkey",
            ondelete="SET NULL",
        ),
        nullable=True,
        comment="video understanding model ID",
    )
    doc_num = Column(Integer, default=0, comment="doc num")
    chunk_num = Column(Integer, default=0, comment="chunk num")
    parser_id = Column(String, index=True, default="naive", comment="default parser ID")
    parser_config = Column(JSON, nullable=False,
                           default=build_default_knowledge_parser_config,
                           comment="default parser config")
    status = Column(Integer, index=True, default=1, comment="is it validate(0: disable, 1: enable, 2:Soft-delete)")
    builtin_metadata_enabled = Column(Integer, default=0, nullable=False, server_default='0',
                                      comment="builtin metadata switch (0: disabled, 1: enabled)")
    created_at = Column(DateTime, default=utcnow_naive)
    updated_at = Column(DateTime, default=utcnow_naive)

    # Relationships
    created_user = relationship("User", backref="created_user")
    embedding = relationship("ModelConfig", foreign_keys=[embedding_id], uselist=False, backref="embedding")
    reranker = relationship("ModelConfig", foreign_keys=[reranker_id], uselist=False, backref="reranker")
    llm = relationship("ModelConfig", foreign_keys=[llm_id], uselist=False, backref="llm")
    image2text = relationship("ModelConfig", foreign_keys=[image2text_id], uselist=False, backref="image2text")

    audio2text = relationship("ModelConfig", foreign_keys=[audio2text_id], uselist=False)
    video2text = relationship("ModelConfig", foreign_keys=[video2text_id], uselist=False)

    @property
    def is_folder(self) -> bool:
        return self.type == KnowledgeType.FOLDER

    @property
    def is_active(self) -> bool:
        return self.status == 1

    @property
    def is_retrievable_leaf(self) -> bool:
        return self.is_active and not self.is_folder and (self.chunk_num or 0) > 0

    @property
    def chunk_mode(self) -> int:
        """获取知识库是否已经使用父子分块模式"""
        # 1. None 还为设置模式
        if "auto_questions" not in self.parser_config and "parent_chunk_mode" not in self.parser_config:
            return 0
        # 2. 此时为通用分块模式
        elif "auto_questions" in self.parser_config and "parent_chunk_mode" not in self.parser_config and not self.parser_config.get(
                "parent_child_mode", False):
            return 1
        # 3. 此时为父子分块模式
        else:
            return 2
