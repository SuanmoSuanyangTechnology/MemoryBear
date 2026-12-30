"""Ports for publishing per-user work units.

``Priority`` is the application's vocabulary: a semantic level, not a broker
number. The executor adapter maps it onto its own transport contract.

``dispatch_index`` is the position of the unit in the caller's burst. It is the
only pacing information the application provides; whether and how to delay the
unit is the adapter's decision.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol


class Priority(StrEnum):
    """How urgent a unit is relative to the caller's other work."""

    INTERACTIVE = "interactive"
    NORMAL = "normal"
    BACKGROUND = "background"


class UnitPublisher(Protocol):
    def publish_automatic_forgetting(self, *, end_user_id: str, inflight_token: str) -> None: ...

    def publish_gds_topology(self, *, end_user_id: str, inflight_token: str) -> None: ...

    def publish_workspace_snapshot(self, workspace_id: str, inflight_token: str) -> None: ...

    def publish_ai_personality(
        self, *, end_user_id: str, workspace_id: str, expected_source_version: str, lock_token: str
    ) -> None: ...

    def publish_user_tags(
        self, *, end_user_id: str, workspace_id: str, inflight_token: str, dispatch_index: int
    ) -> None: ...

    def publish_expired_end_user_delete(
        self, *, end_user_id: str, inflight_token: str
    ) -> None: ...

    def publish_draft_data_clean(self, *, end_user_id: str) -> None: ...

    def publish_profile_cache(
        self,
        *,
        end_user_id: str,
        workspace_id: str,
        language: str,
        refresh_insight: bool,
        refresh_summary: bool,
        priority: Priority,
        dispatch_index: int,
    ) -> None: ...

    def publish_emotion_stats(self, *, end_user_id: str, inflight_token: str) -> None: ...

    def publish_implicit_emotions(
        self,
        *,
        end_user_id: str,
        workspace_id: str | None,
        inflight_token: str,
        mode: str,
    ) -> None: ...

    def publish_interest_distribution(
        self,
        *,
        end_user_id: str,
        workspace_id: str,
        language: str,
        limit: int,
        write_cache: bool,
        priority: Priority,
        dispatch_index: int,
    ) -> None: ...

    def publish_metadata_migration(
        self,
        *,
        end_user_id: str,
        workspace_id: str,
        language: str,
        priority: str,
        dispatch_index: int,
    ) -> None: ...

    def publish_scene_community(
        self,
        *,
        end_user_id: str,
        trigger: str,
        priority: Priority,
    ) -> str: ...

    def publish_scene_summary(self, *, payload: dict[str, object], priority: Priority) -> str: ...

    def publish_reembed_job(self, *, job_id: str) -> str | None: ...

    def publish_reembed_end_user(
        self, *, job_id: str, end_user_id: str
    ) -> str | None: ...
