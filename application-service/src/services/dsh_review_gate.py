"""Publish gate for dsh_agent applications (evaluation + human review).

The gate is opt-in per application via ``AgentConfig.features.dsh_review_gate``;
the dsh builder turns it on when it creates a draft. Console-created dsh agents
without the flag keep the plain publish path so local validation stays simple.

Evidence rows live in ``app_dsh_reviews``. An evaluation or review only counts
while the draft config still equals the snapshot it was decided against, so any
later draft edit re-arms the gate.
"""

from __future__ import annotations

import uuid
from typing import Any

from error_core.messages import user_message
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import BizCode, BusinessException
from ..i18n import get_current_locale
from ..models.agent_app_config_model import AgentConfig
from ..models.app_dsh_review_model import AppDshReview
from ..models.app_model import App

DSH_REVIEW_GATE_FEATURE = "dsh_review_gate"


def _business_error(code: BizCode) -> BusinessException:
    message = user_message(code.value, get_current_locale()) or code.name
    return BusinessException(message, code)


def get_agent_config(db: Session, app_id: uuid.UUID) -> AgentConfig | None:
    stmt = (
        select(AgentConfig)
        .where(AgentConfig.app_id == app_id, AgentConfig.is_active.is_(True))
        .order_by(AgentConfig.updated_at.desc())
    )
    return db.scalars(stmt).first()


def dsh_review_gate_enabled(agent_cfg: AgentConfig | None) -> bool:
    if agent_cfg is None or not isinstance(agent_cfg.features, dict):
        return False
    return bool(agent_cfg.features.get(DSH_REVIEW_GATE_FEATURE))


def draft_config_snapshot(agent_cfg: AgentConfig) -> dict[str, Any]:
    """Canonical, comparable view of the draft resources.

    Id lists are sorted so reordering the same selection never invalidates the
    evaluation or review evidence.
    """

    tools = sorted(
        {
            str(item.get("tool_id"))
            for item in (agent_cfg.tools or [])
            if isinstance(item, dict) and item.get("enabled") and item.get("tool_id")
        }
    )
    skills = sorted(
        {
            str(skill_id)
            for skill_id in ((agent_cfg.skills or {}).get("skill_ids") or [])
            if skill_id
        }
    )
    kbs = sorted(
        {
            str(kb.get("kb_id"))
            for kb in ((agent_cfg.knowledge_retrieval or {}).get("knowledge_bases") or [])
            if isinstance(kb, dict) and kb.get("kb_id")
        }
    )
    return {
        "system_prompt": agent_cfg.system_prompt or "",
        "model_config_id": (
            str(agent_cfg.default_model_config_id)
            if agent_cfg.default_model_config_id
            else ""
        ),
        "tool_ids": tools,
        "skill_ids": skills,
        "kb_ids": kbs,
        "memory_enabled": bool((agent_cfg.memory or {}).get("enabled")),
    }


def _snapshot_matches(stored: Any, current: dict[str, Any]) -> bool:
    return isinstance(stored, dict) and stored == current


def _latest(db: Session, app_id: uuid.UUID, kind: str) -> AppDshReview | None:
    stmt = (
        select(AppDshReview)
        .where(AppDshReview.app_id == app_id, AppDshReview.kind == kind)
        .order_by(AppDshReview.created_at.desc())
        .limit(1)
    )
    return db.scalars(stmt).first()


def assert_dsh_publish_gate(db: Session, app: App) -> None:
    """Reject publishing when the latest evaluation/review no longer covers the draft."""

    agent_cfg = get_agent_config(db, app.id)
    if not dsh_review_gate_enabled(agent_cfg):
        return
    current = draft_config_snapshot(agent_cfg)

    evaluation = _latest(db, app.id, "evaluation")
    if (
        evaluation is None
        or evaluation.status != "passed"
        or not _snapshot_matches(evaluation.config_snapshot, current)
    ):
        raise _business_error(BizCode.RUNTIME_EVALUATION_REQUIRED)

    review = _latest(db, app.id, "review")
    if (
        review is None
        or review.status != "approved"
        or not _snapshot_matches(review.config_snapshot, current)
    ):
        raise _business_error(BizCode.RUNTIME_REVIEW_REQUIRED)


def assert_dsh_approvable(
    db: Session,
    app: App,
    *,
    agent_cfg: AgentConfig,
) -> None:
    """Human approval still requires a passing evaluation over the same draft."""

    current = draft_config_snapshot(agent_cfg)
    evaluation = _latest(db, app.id, "evaluation")
    if (
        evaluation is None
        or evaluation.status != "passed"
        or not _snapshot_matches(evaluation.config_snapshot, current)
    ):
        raise _business_error(BizCode.RUNTIME_EVALUATION_REQUIRED)


__all__ = [
    "DSH_REVIEW_GATE_FEATURE",
    "assert_dsh_approvable",
    "assert_dsh_publish_gate",
    "draft_config_snapshot",
    "dsh_review_gate_enabled",
    "get_agent_config",
]
