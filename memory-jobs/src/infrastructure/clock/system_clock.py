"""System clock adapter."""

from __future__ import annotations

from datetime import datetime

from src.application.ports.shared.clock import Clock
from src.domain.shared.clock import utc_now_naive


class SystemClock(Clock):
    def now(self) -> datetime:
        return utc_now_naive()
