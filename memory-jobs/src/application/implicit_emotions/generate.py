"""Generate the Dashboard's four implicit-profile sections from graph evidence."""

import logging
from collections.abc import Callable
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from datetime import datetime
from typing import Any

from src.application.implicit_emotions.analyzers.dimension_analyzer import DimensionAnalyzer
from src.application.implicit_emotions.analyzers.habit_analyzer import HabitAnalyzer
from src.application.implicit_emotions.analyzers.interest_analyzer import InterestAnalyzer
from src.application.implicit_emotions.analyzers.preference_analyzer import PreferenceAnalyzer
from src.application.implicit_emotions.habit_detector import HabitDetector
from src.application.implicit_emotions.model import ImplicitMemoryLLMClient
from src.application.implicit_emotions.schemas import UserMemorySummary, to_timestamp_ms
from src.application.ports.implicit_emotions import ImplicitSummarySource
from src.application.ports.shared.chat_model_factory import ChatModelFactory
from src.application.ports.shared.prompts import PromptCatalog
from src.application.shared.generation import model_for_context
from src.domain.shared.clock import utc_now_naive

logger = logging.getLogger(__name__)
# Shared by jobs in this process so concurrent users do not each start a pool.
_ANALYSIS_POOL = ThreadPoolExecutor(max_workers=32, thread_name_prefix="implicit-profile")


def _as_summary(row: dict[str, Any]) -> UserMemorySummary:
    timestamp = row.get("created_at")
    if isinstance(timestamp, str):
        timestamp = datetime.fromisoformat(timestamp)
    elif hasattr(timestamp, "to_native"):
        timestamp = timestamp.to_native()
    elif timestamp is None:
        timestamp = utc_now_naive()
    return UserMemorySummary(
        summary_id=row.get("id") or row.get("uuid") or "",
        user_content=row["content"],
        timestamp=timestamp,
        confidence_score=1.0,
        summary_type=row["summary_type"],
    )


class GenerateImplicitProfile:
    def __init__(
        self,
        summaries: ImplicitSummarySource,
        models: ChatModelFactory,
        prompts: PromptCatalog,
    ) -> None:
        self._summaries = summaries
        self._models = models
        self._prompts = prompts

    def execute(self, context: dict[str, Any], heartbeat: Callable[[], None]) -> dict[str, object]:
        uid = context["end_user_id"]
        model = model_for_context(self._models, context)
        rows = self._summaries.summaries(uid, limit=1000)
        if len(rows) < 5:
            return empty_profile()
        evidence: list[UserMemorySummary] = []
        for row in rows:
            try:
                evidence.append(_as_summary(row))
            except Exception:
                logger.warning("Skipping invalid implicit-profile summary user=%s", uid)

        llm = ImplicitMemoryLLMClient(model, self._prompts.implicit_profile, heartbeat)
        preference_job = _ANALYSIS_POOL.submit(
            PreferenceAnalyzer(llm).analyze_preferences, uid, evidence
        )
        portrait_job = _ANALYSIS_POOL.submit(
            DimensionAnalyzer(llm).analyze_dimensions, uid, evidence
        )
        interest_job = _ANALYSIS_POOL.submit(
            InterestAnalyzer(llm).analyze_interests, uid, evidence
        )
        habit_job = _ANALYSIS_POOL.submit(
            HabitDetector(HabitAnalyzer(llm)).detect_habits, uid, evidence
        )
        completed, pending = wait(
            (preference_job, portrait_job, interest_job, habit_job), return_when=FIRST_EXCEPTION
        )
        for job in pending:
            job.cancel()
        for job in completed:
            job.result()
        preferences = preference_job.result()
        portrait = portrait_job.result()
        interests = interest_job.result()
        habits = habit_job.result()
        preferences = sorted(
            (item for item in preferences if item.confidence_score >= 0.5),
            key=lambda item: (item.confidence_score, item.updated_at),
            reverse=True,
        )
        habits.sort(key=lambda item: (item.confidence_level, item.last_observed), reverse=True)
        return {
            "preferences": [item.model_dump(mode="json") for item in preferences],
            "portrait": portrait.model_dump(mode="json"),
            "interest_areas": interests.model_dump(mode="json"),
            "habits": [item.model_dump(mode="json") for item in habits],
        }


def empty_profile() -> dict[str, object]:
    """Build the empty profile when the combined summary count is insufficient."""
    now_ms = to_timestamp_ms(utc_now_naive())
    insufficient = "Insufficient data for analysis"

    def _empty_dimension(name: str) -> dict:
        return {
            "evidence": [insufficient],
            "reasoning": f"No clear evidence found for {name} dimension",
            "percentage": 0.0,
            "dimension_name": name,
            "confidence_level": 20,
        }

    def _empty_category(name: str) -> dict:
        return {
            "evidence": [insufficient],
            "percentage": 25.0,
            "category_name": name,
            "trending_direction": None,
        }

    return {
        "habits": [],
        "portrait": {
            "aesthetic": _empty_dimension("aesthetic"),
            "creativity": _empty_dimension("creativity"),
            "literature": _empty_dimension("literature"),
            "technology": _empty_dimension("technology"),
            "historical_trends": None,
            "analysis_timestamp": now_ms,
            "total_summaries_analyzed": 0,
        },
        "preferences": [],
        "interest_areas": {
            "art": _empty_category("art"),
            "tech": _empty_category("tech"),
            "music": _empty_category("music"),
            "lifestyle": _empty_category("lifestyle"),
            "analysis_timestamp": now_ms,
            "total_summaries_analyzed": 0,
        },
    }
