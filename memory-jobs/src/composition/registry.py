"""The task-domain registry the container assembles.

This tuple is the single list of task domains: adding a domain means adding its
``build_*_wiring`` here, and ``Container`` never changes. The order is the
construction order; each ``name`` is the attribute tasks reach through
``get_container().<name>``. ``scripts/check_import_boundaries.py`` derives its
allowlist by parsing this tuple, so a new domain needs no second list.

Every ``build`` must stay assembly-only: construct adapters and facades, but
never open a connection, query, or block. Creating a lazy client object is fine
even when it initializes a driver or a pool (for example SQLAlchemy's
``create_engine`` opens no connection until first use), so ``build`` may hand a
sessionmaker to the Unit of Work; it must not perform network I/O. The container
builds all registered modules eagerly at startup, so one build that blocks would
delay or break every task, not just its own domain.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from src.composition.admission import build_admission_wiring
from src.composition.ai_personality import build_ai_personality_wiring
from src.composition.automatic_forgetting import build_automatic_forgetting_wiring
from src.composition.draft_data import build_draft_data_wiring
from src.composition.emotion import build_emotion_wiring
from src.composition.emotion_stats import build_emotion_stats_wiring
from src.composition.expired_end_user import build_expired_end_user_wiring
from src.composition.fast_write import build_fast_write_wiring
from src.composition.field_backfill import build_field_backfill_wiring
from src.composition.flush import build_flush_wiring
from src.composition.forgetting import build_forgetting_wiring
from src.composition.gds_topology import build_gds_topology_wiring
from src.composition.graph_write import build_graph_write_wiring
from src.composition.implicit_emotions import build_implicit_emotions_wiring
from src.composition.interest import build_interest_wiring
from src.composition.memory_increment import (
    build_memory_increment_wiring,
    build_write_total_memory_wiring,
)
from src.composition.metadata_migration import build_metadata_migration_wiring
from src.composition.outbox import build_outbox_wiring
from src.composition.profile_cache import build_profile_cache_wiring
from src.composition.rag_profile import build_rag_profile_wiring
from src.composition.rag_write import build_rag_write_wiring
from src.composition.reembed import build_reembed_wiring
from src.composition.scene_community import build_scene_community_wiring
from src.composition.scene_summary import build_scene_summary_wiring
from src.composition.shared import SharedDependencies
from src.composition.user_tags import build_user_tags_wiring
from src.composition.working_memory import build_working_memory_wiring
from src.composition.workspace_statistics import build_workspace_statistics_wiring
from src.extensions import extension_domains, load_extensions
from src.runtime import JobsRuntime


@dataclass(frozen=True, slots=True)
class DomainModule:
    """One task domain: the container attribute name and how to build it."""

    name: str
    #: Pure assembly: adapters and facades only, no I/O (see the module docstring).
    build: Callable[[JobsRuntime, SharedDependencies], Any]


MODULES: tuple[DomainModule, ...] = (
    DomainModule(name="field_backfill", build=build_field_backfill_wiring),
    DomainModule(name="rag_profile", build=build_rag_profile_wiring),
    DomainModule(name="automatic_forgetting", build=build_automatic_forgetting_wiring),
    DomainModule(name="emotion", build=build_emotion_wiring),
    DomainModule(name="emotion_stats", build=build_emotion_stats_wiring),
    DomainModule(name="forgetting", build=build_forgetting_wiring),
    DomainModule(name="gds_topology", build=build_gds_topology_wiring),
    DomainModule(name="user_tags", build=build_user_tags_wiring),
    DomainModule(name="expired_end_user", build=build_expired_end_user_wiring),
    DomainModule(name="draft_data", build=build_draft_data_wiring),
    DomainModule(name="workspace_statistics", build=build_workspace_statistics_wiring),
    DomainModule(name="working_memory", build=build_working_memory_wiring),
    DomainModule(name="profile_cache", build=build_profile_cache_wiring),
    DomainModule(name="write_total_memory", build=build_write_total_memory_wiring),
    DomainModule(name="memory_increment", build=build_memory_increment_wiring),
    DomainModule(name="metadata_migration", build=build_metadata_migration_wiring),
    DomainModule(name="ai_personality", build=build_ai_personality_wiring),
    DomainModule(name="implicit_emotions", build=build_implicit_emotions_wiring),
    DomainModule(name="interest", build=build_interest_wiring),
    DomainModule(name="admission", build=build_admission_wiring),
    DomainModule(name="outbox", build=build_outbox_wiring),
    DomainModule(name="fast_write", build=build_fast_write_wiring),
    DomainModule(name="rag_write", build=build_rag_write_wiring),
    DomainModule(name="graph_write", build=build_graph_write_wiring),
    DomainModule(name="flush", build=build_flush_wiring),
    DomainModule(name="scene_summary", build=build_scene_summary_wiring),
    DomainModule(name="scene_community", build=build_scene_community_wiring),
    DomainModule(name="reembed", build=build_reembed_wiring),
)


def get_modules() -> tuple[DomainModule, ...]:
    """The open-build domains followed by every configured extension domain.

    Resolved when the container is built, not at import, so an extension module
    may import the host composition root without re-entering this module.
    """

    return MODULES + tuple(
        DomainModule(name=domain.name, build=domain.build)
        for domain in extension_domains(load_extensions())
    )
