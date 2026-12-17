"""User payloads for the management plane (host wire-compatible).

Field names, constraints and millisecond timestamp rendering mirror
``core/api/app/schemas/user_schema.py`` for the schemas the migrated routes
consume. ``UserUpdate`` / ``ChangeEmailRequest`` / ``ChangePasswordResponse``
are not ported: no migrated route consumes them.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    field_validator,
    model_validator,
)

from src.core.datetime_utils import to_timestamp_ms
from src.models.workspace_model import WorkspaceRole


class UserBase(BaseModel):
    username: str
    email: EmailStr


class UserCreate(UserBase):
    """新建用户。

    ``role`` 与 ``workspace_id`` 是给「用户管理 → 创建用户」用的：租户管理员
    只建号（``is_superuser=True``）；空间管理员/空间成员建号后直接写入一条
    空间成员关系，因此必须带 ``workspace_id``。不传 role 时保持老行为（建租户
    管理员），老调用方不需要改。
    """

    password: str
    role: Literal["tenant_admin", "manager", "member"] | None = Field(
        default=None,
        description="角色：租户管理员 / 空间管理员 / 空间成员",
    )
    workspace_id: uuid.UUID | None = Field(
        default=None,
        description="所属空间；角色为空间管理员或空间成员时必填",
    )

    @model_validator(mode="after")
    def _require_workspace_for_space_role(self) -> "UserCreate":
        role = self.role or "tenant_admin"
        if role != "tenant_admin" and self.workspace_id is None:
            raise ValueError("空间管理员/空间成员必须指定所属空间")
        if role == "tenant_admin" and self.workspace_id is not None:
            raise ValueError("租户管理员不分配空间")
        return self


class UserWorkspaceAssign(BaseModel):
    """给既有用户追加一个空间（用户详情 → 空间权限 → 分配空间）。"""

    workspace_id: uuid.UUID = Field(..., description="要加入的空间")
    role: Literal["manager", "member"] = Field(..., description="空间角色")


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(..., description="当前密码")
    new_password: str = Field(..., min_length=6, description="新密码，至少6位")


class AdminChangePasswordRequest(BaseModel):
    user_id: uuid.UUID = Field(..., description="要修改密码的用户ID")
    new_password: str | None = Field(
        None,
        min_length=6,
        description="新密码，至少6位。如果不提供则自动生成随机密码",
    )


class SendEmailCodeRequest(BaseModel):
    email: EmailStr = Field(..., description="邮箱地址")


class VerifyEmailCodeRequest(BaseModel):
    new_email: EmailStr = Field(..., description="新邮箱地址")
    code: str = Field(..., min_length=6, max_length=6, description="验证码")


class VerifyPasswordRequest(BaseModel):
    password: str = Field(..., description="密码")


class LanguagePreferenceRequest(BaseModel):
    language: str = Field(
        ...,
        min_length=2,
        max_length=10,
        description="语言代码，如 'zh', 'en'",
    )


class LanguagePreferenceResponse(BaseModel):
    language: str = Field(..., description="当前语言偏好")


class User(UserBase):
    id: uuid.UUID
    is_active: bool
    is_superuser: bool
    created_at: int
    last_login_at: int | None = None
    current_workspace_id: uuid.UUID | None = None
    current_workspace_name: str | None = None
    role: WorkspaceRole | None = None
    preferred_language: str | None = "zh"
    phone: str | None = None
    permissions: list[str] | None = None

    @field_validator("created_at", mode="before")
    @classmethod
    def _created_at_to_ms(cls, value):
        if isinstance(value, datetime.datetime):
            return to_timestamp_ms(value)
        if isinstance(value, (int, float)):
            return int(value)
        return value

    @field_validator("last_login_at", mode="before")
    @classmethod
    def _last_login_to_ms(cls, value):
        if value is None:
            return None
        if isinstance(value, datetime.datetime):
            return to_timestamp_ms(value)
        if isinstance(value, (int, float)):
            return int(value)
        return value

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)
