"""Read-only mirror of model-service ``model_configs`` / ``model_bases``.

Only the columns the workspace-model surface needs to resolve model names and
deprecation state: the config id and names, its base-model link, and the base
model's ``is_deprecated`` flag. The schema is owned by model-service (no DDL,
no FKs or relationships here); mirror any column change on that side.
"""

from sqlalchemy import Boolean, Column, String
from sqlalchemy.dialects.postgresql import UUID

from src.models.base import ReadOnlyBase


class ModelBase(ReadOnlyBase):
    __tablename__ = "model_bases"

    id = Column(UUID(as_uuid=True), primary_key=True)
    is_deprecated = Column(Boolean, default=False, nullable=False)


class ModelConfig(ReadOnlyBase):
    __tablename__ = "model_configs"

    id = Column(UUID(as_uuid=True), primary_key=True)
    model_id = Column(UUID(as_uuid=True), nullable=True)
    tenant_id = Column(UUID(as_uuid=True), nullable=False)
    provider = Column(String, nullable=False)
    is_public = Column(Boolean, default=False, nullable=False)
    name = Column(String, nullable=False)
    display_name = Column(String(255), nullable=True)
