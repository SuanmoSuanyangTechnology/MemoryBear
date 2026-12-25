"""Transient runtime model-key shell; never persisted to a database table."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class RuntimeModelKey:
    """Runtime fields consumed by model clients and legacy-compatible callers."""

    id: uuid.UUID | None = None
    model_name: str = ""
    provider: str = ""
    api_key: str | None = ""
    api_base: str | None = None
    capability: list[str] = field(default_factory=list)
    is_omni: bool = False
    input_modalities: list[str] = field(default_factory=list)
    output_modalities: list[str] = field(default_factory=list)
    features: list[str] = field(default_factory=list)
    tenant_id: str | None = None
    model_config_id: str | None = None
    channel_id: str | None = None
    failover_plan: Any = None
    is_active: bool = True
    usage_count: str = "0"
    last_used_at: datetime | None = None
    priority: str = "1"
