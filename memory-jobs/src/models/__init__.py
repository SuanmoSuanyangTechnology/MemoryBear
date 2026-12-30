"""Host-owned table mappings.

Every model here is a reference: the DDL and migrations live with the service
that owns the schema. Import from this package rather than a submodule so a table
can move between modules without touching callers.
"""

from __future__ import annotations

from src.models.app_model import App
from src.models.end_user_model import (
    IDENTITY_STATUS_TEMPORARY,
    EndUser,
    EndUserMerge,
)
from src.models.memory_display_record_model import MemoryDisplayRecord
from src.models.memory_generation_model import (
    EndUserInfo,
    MemoryConfigRow,
    ModelBase,
    ModelConfig,
    WorkspaceDefaultModelPreset,
)
from src.models.memory_increment_model import MemoryIncrement
from src.models.memory_reembed_model import MemoryReembedJob, MemoryReembedJobUser
from src.models.outbox_model import OutboxEvent
from src.models.perceptual_model import MemoryPerceptualModel
from src.models.user_model import User
from src.models.workspace_model import Workspace

__all__ = [
    "App",
    "IDENTITY_STATUS_TEMPORARY",
    "EndUser",
    "EndUserInfo",
    "EndUserMerge",
    "MemoryConfigRow",
    "MemoryDisplayRecord",
    "MemoryIncrement",
    "MemoryPerceptualModel",
    "MemoryReembedJob",
    "MemoryReembedJobUser",
    "ModelBase",
    "ModelConfig",
    "OutboxEvent",
    "User",
    "Workspace",
    "WorkspaceDefaultModelPreset",
]

from src.models.conversation_model import Conversation, ConversationDetail, Message
from src.models.memory_message_model import MemoryMessage

__all__ += ["Conversation", "ConversationDetail", "MemoryMessage", "Message"]
