"""Read-only mapping of the host-owned ``users`` table.

Used only by draft end-user lookup queries. This service owns no schema: do
not write through this model or derive DDL from it.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Column
from sqlalchemy.dialects.postgresql import UUID

from src.models.base import Base


class User(Base):
    __tablename__ = "users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
