"""Synchronous boundaries for the migrated SceneCommunity execution chain."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID, uuid4

from src.application.ports.shared.chat_model import ChatModel


@dataclass(frozen=True, slots=True)
class SceneCommunityConfig:
    config_id: UUID
    tenant_id: UUID
    llm_model_id: UUID
    embedding_model_id: UUID
    batch_trigger_count: int = 20
    candidate_community_limit: int = 3
    compare_all_same_category_communities: bool = False

    def __post_init__(self) -> None:
        if not 1 <= self.batch_trigger_count <= 50:
            raise ValueError("batch_trigger_count must be between 1 and 50")
        if not 1 <= self.candidate_community_limit <= 8:
            raise ValueError("candidate_community_limit must be between 1 and 8")


@dataclass(frozen=True, slots=True)
class SceneCommunityOntology:
    available_categories: tuple[dict[str, Any], ...]
    boundary_by_code: dict[str, dict[str, Any]]

    def category_boundary(self, category_l1: str) -> dict[str, Any]:
        try:
            return self.boundary_by_code[category_l1]
        except KeyError as exc:
            raise ValueError(f"unknown SceneCommunity category: {category_l1}") from exc


class SceneNodeLabel(StrEnum):
    SCENE_SUMMARY = "SceneSummary"
    SCENE_COMMUNITY = "SceneCommunity"


class OutboxOperation(StrEnum):
    UPSERT = "upsert"


@dataclass(frozen=True, slots=True)
class SceneMutationIdentity:
    label: SceneNodeLabel
    element_id: str
    node_id: str


@dataclass(frozen=True, slots=True)
class SceneOutboxEvent:
    label: SceneNodeLabel
    node_id: str
    operation: OutboxOperation = OutboxOperation.UPSERT
    id: UUID = field(default_factory=uuid4)


class OutboxEnqueueError(RuntimeError):
    primary_committed = True

    def __init__(self, event_ids: Sequence[UUID], reason: str) -> None:
        self.event_ids = tuple(event_ids)
        self.reason = reason
        super().__init__(f"Primary committed; Outbox enqueue failed ({reason})")


class SceneStorageOutboxError(OutboxEnqueueError):
    def __init__(
        self, cause: OutboxEnqueueError, affected_nodes: Sequence[SceneMutationIdentity]
    ) -> None:
        super().__init__(cause.event_ids, cause.reason)
        self.affected_nodes = tuple(affected_nodes)


class SceneCommunityConfiguration(Protocol):
    def resolve_owner(self, end_user_id: str) -> str: ...

    def load(self, end_user_id: str) -> SceneCommunityConfig | None: ...

    def filter_existing_ids(self, end_user_ids: Sequence[UUID]) -> set[str]: ...


class SceneCommunityStorage(Protocol):
    def list_pending_user_ids(self, after_end_user_id: str) -> list[str]: ...

    def count_inactive(self, end_user_id: str) -> int: ...

    def load_inactive_batch(self, end_user_id: str, batch_size: int) -> list[dict[str, Any]]: ...

    def load_candidate_communities(
        self,
        *,
        end_user_id: str,
        category_l1: str,
        summary_embedding: list[float],
        candidate_limit: int,
        compare_all: bool,
    ) -> list[dict[str, Any]]: ...

    def load_community_members(
        self, end_user_id: str, community_ids: Sequence[str]
    ) -> dict[str, list[dict[str, Any]]]: ...

    def commit_batch(
        self,
        *,
        end_user_id: str,
        communities: Sequence[dict[str, Any]],
        assignments: Sequence[dict[str, Any]],
    ) -> list[SceneMutationIdentity]: ...


class SceneCommunityModels(Protocol):
    def validate_models(
        self, llm_model_id: UUID, embedding_model_id: UUID, tenant_id: UUID
    ) -> None: ...

    def chat_model(self, config_id: UUID, tenant_id: UUID) -> ChatModel: ...

    def embed_texts(
        self, config_id: UUID, tenant_id: UUID, texts: list[str]
    ) -> list[list[float]]: ...


class SceneCommunityResources(Protocol):
    def ontology(self) -> SceneCommunityOntology: ...

    def render(self, prompt_name: str, payload: dict[str, Any]) -> str: ...


class SceneCommunityDisplay(Protocol):
    def save(self, end_user_id: str, result: dict[str, Any]) -> None: ...


class SceneLock(Protocol):
    def acquire(self) -> bool: ...

    def ensure_valid(self) -> None: ...

    def release(self) -> None: ...


class SceneCommunityLocks(Protocol):
    def user_write(self, end_user_id: str) -> SceneLock: ...

    def pending_scan(self) -> SceneLock: ...


class SceneCommunityOutbox(Protocol):
    def enqueue_many(self, events: list[SceneOutboxEvent]) -> None: ...
