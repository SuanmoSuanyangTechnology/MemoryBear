import datetime
import uuid
from enum import IntEnum

from sqlalchemy import Column, ForeignKey, Index, Integer, DateTime, String, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.dialects.postgresql import JSONB

from app.db import Base
from app.core.utils.datetime_utils import utcnow_naive
from app.schemas.app_schema import FileType


class PerceptualType(IntEnum):
    VISION = 1
    AUDIO = 2
    TEXT = 3
    CONVERSATION = 4

    @staticmethod
    def trans_from_file_type(file_type: FileType | str):
        type_map = {
            FileType.IMAGE: PerceptualType.VISION,
            FileType.AUDIO: PerceptualType.AUDIO,
            FileType.VIDEO: PerceptualType.VISION,
            FileType.DOCUMENT: PerceptualType.TEXT
        }
        return type_map.get(file_type, PerceptualType.TEXT)


class FileStorageService(IntEnum):
    LOCAL = 1
    REMOTE = 2


class MemoryPerceptualModel(Base):
    __tablename__ = "memory_perceptual"
    __table_args__ = (
        # 时间线按 end_user_id + created_time 过滤/排序（created_time 区间条件用）
        Index(
            "ix_memory_perceptual_end_user_created_time",
            "end_user_id",
            "created_time",
        ),
        # 文件名关键词搜索（ILIKE '%kw%'）用：需 pg_trgm 扩展；关键词 <3 字符时索引不生效
        Index(
            "ix_memory_perceptual_file_name_trgm",
            "file_name",
            postgresql_using="gin",
            postgresql_ops={"file_name": "gin_trgm_ops"},
        ),
        # 摘要关键词搜索（ILIKE '%kw%'）用：需 pg_trgm 扩展；关键词 <3 字符时索引不生效
        Index(
            "ix_memory_perceptual_summary_trgm",
            "summary",
            postgresql_using="gin",
            postgresql_ops={"summary": "gin_trgm_ops"},
        ),
        # 内容关键词 meta_data['content'] ->> 'keywords' 搜索用：表达式 GIN trigram 索引；
        # 需 pg_trgm 扩展；关键词 <3 字符时索引不生效
        Index(
            "ix_memory_perceptual_keywords_trgm",
            text("(((meta_data['content']) ->> 'keywords')) gin_trgm_ops"),
            postgresql_using="gin",
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    end_user_id = Column(UUID(as_uuid=True), ForeignKey("end_users.id"), index=True)

    perceptual_type = Column(Integer, index=True, nullable=False, comment="感知类型")

    storage_service = Column(Integer, default=0, comment="存储服务类型")
    file_path = Column(String, nullable=False, comment="文件路径")
    file_name = Column(String, nullable=False, comment="文件名称")
    file_ext = Column(String, nullable=False, comment="文件后缀名")

    summary = Column(String, comment="摘要")
    meta_data = Column(JSONB, comment="元信息")

    created_time = Column(DateTime, default=utcnow_naive, comment="创建时间")
