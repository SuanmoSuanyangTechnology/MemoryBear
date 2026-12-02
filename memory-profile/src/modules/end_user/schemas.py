"""Transport schemas for end-user callbacks and privacy mode.

The callback shapes mirror what the application service sends:

* ``DomainInfoBody`` — ``POST /end-user/domain-profile``: one end user, no options;
* ``InfoUpdateBody`` — ``POST /end-user/info-update``: the host
  ``EndUserInfoUpdate``, whose only writable fields are the display name and the
  alias list.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class DomainInfoBody(BaseModel):
    """Body of ``POST /internal/v1/end-user/domain-info``."""

    end_user_id: str


class InfoUpdateBody(BaseModel):
    """Body of ``POST /internal/v1/end-user/info/update``.

    ``meta_data`` stays accepted for wire compatibility but is never written: the
    extraction pipeline owns that column, and echoing the display projection back
    would clear it.
    """

    end_user_id: str
    other_name: str | None = None
    aliases: list[Any] | None = None
    meta_data: dict[str, Any] | None = Field(default=None)


class PrivacyModeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_privacy_mode: StrictBool


class PrivacyModeData(BaseModel):
    end_user_id: UUID
    is_privacy_mode: bool


__all__ = ["DomainInfoBody", "InfoUpdateBody", "PrivacyModeBody", "PrivacyModeData"]
