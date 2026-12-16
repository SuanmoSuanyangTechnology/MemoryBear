"""Ports for per-user work reservations and write-lock coordination."""

from __future__ import annotations

from typing import Protocol

from src.application.ports.shared.lock import WriteLock


class UserCoordination(Protocol):
    def reserve(self, end_user_id: str, token: str, ttl: int) -> bool: ...

    def current_token(self, end_user_id: str) -> str | None: ...

    def release(self, end_user_id: str, token: str) -> None: ...

    def write_lock(self, end_user_id: str) -> WriteLock: ...


class UserCoordinationProvider(Protocol):
    def connect(self) -> UserCoordination | None: ...
