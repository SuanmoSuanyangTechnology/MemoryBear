"""Read-only mapping for the API-owned workspace membership table."""

from sqlalchemy import Boolean, Column, String
from sqlalchemy.dialects.postgresql import UUID

from src.models.base import ReadOnlyBase


class WorkspaceMember(ReadOnlyBase):
    __tablename__ = "workspace_members"

    id = Column(UUID(as_uuid=True), primary_key=True)
    user_id = Column(UUID(as_uuid=True), nullable=False)
    workspace_id = Column(UUID(as_uuid=True), nullable=False)
    is_active = Column(Boolean, nullable=True)
    # 权限包推租户角色用：manager → space_admin，其余 → space_member。
    # 库里是 PG 枚举，只读映射按字符串取 value 即可，不建枚举类型。
    role = Column(String, nullable=False)
