"""Read-only mapping of the API-owned apps table."""

# 映射 API 已有的 apps 表，供字段回填筛选关联应用、校验工作空间及启用状态并加行锁，不创建新表。

from sqlalchemy import Boolean, Column
from sqlalchemy.dialects.postgresql import UUID

from src.models.base import Base


class App(Base):
    __tablename__ = "apps"

    id = Column(UUID(as_uuid=True), primary_key=True)
    workspace_id = Column(UUID(as_uuid=True), nullable=False)
    is_active = Column(Boolean, nullable=False)
