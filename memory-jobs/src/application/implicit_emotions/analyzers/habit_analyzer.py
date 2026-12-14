"""Habit Analyzer for Implicit Memory System

This module implements LLM-based behavioral habit analysis from user memory summaries.
It identifies recurring behavioral patterns, temporal patterns, and consolidates
similar habits with confidence scoring.
"""

import logging
from datetime import UTC, datetime

from pydantic import BaseModel, Field

from src.application.implicit_emotions.model import ImplicitAnalysisError, ImplicitMemoryLLMClient
from src.application.implicit_emotions.schemas import (
    BehaviorHabit,
    FrequencyPattern,
    UserMemorySummary,
)
from src.domain.shared.clock import utc_now_naive

logger = logging.getLogger(__name__)


class HabitData(BaseModel):
    """Individual habit analysis data."""

    habit_description: str
    frequency_pattern: str
    time_context: str
    confidence_level: int = 50  # Default to medium confidence
    supporting_summaries: list[str] = Field(default_factory=list)
    specific_examples: list[str] = Field(default_factory=list)
    is_current: bool = True


class HabitAnalysisResponse(BaseModel):
    """Response model for habit analysis."""

    habits: list[HabitData] = Field(default_factory=list)


class HabitAnalyzer:
    """Analyzes user memory summaries to extract behavioral habits."""

    def __init__(self, llm: ImplicitMemoryLLMClient) -> None:
        self._llm_client = llm

    def analyze_habits(
        self,
        user_id: str,
        user_summaries: list[UserMemorySummary],
    ) -> list[BehaviorHabit]:
        """Analyze user summaries to extract behavioral habits.

        Args:
            user_id: Target user ID
            user_summaries: List of user-specific memory summaries

        Returns:
            List of extracted behavioral habits

        Raises:
            ImplicitAnalysisError: If LLM analysis fails
        """
        if not user_summaries:
            logger.warning(f"No summaries provided for user {user_id}")
            return []

        try:
            logger.info(f"Analyzing habits for user {user_id} with {len(user_summaries)} summaries")

            # Use the LLM client wrapper for analysis
            response = self._llm_client.analyze_habits(
                user_summaries=user_summaries,
                user_id=user_id,
            )

            # Convert to BehaviorHabit objects
            behavior_habits = []

            for habit_data in response.get("habits", []):
                try:
                    # Handle habit_data as dictionary
                    supporting_summaries = habit_data.get("supporting_summaries", [])
                    specific_examples = habit_data.get("specific_examples", [])

                    # Determine observation dates from summaries
                    first_observed, last_observed = self._determine_observation_dates(
                        user_summaries, supporting_summaries
                    )

                    behavior_habit = BehaviorHabit(
                        habit_description=habit_data.get("habit_description", ""),
                        frequency_pattern=self._validate_frequency_pattern(
                            habit_data.get("frequency_pattern", "occasional")
                        ),
                        time_context=habit_data.get("time_context", ""),
                        confidence_level=self._validate_confidence_level(
                            habit_data.get("confidence_level", 50)
                        ),
                        specific_examples=specific_examples,
                        first_observed=first_observed,
                        last_observed=last_observed,
                        is_current=habit_data.get("is_current", True),
                    )

                    # Validate habit
                    if self._is_valid_habit(behavior_habit):
                        behavior_habits.append(behavior_habit)
                    else:
                        logger.warning("Invalid habit skipped user=%s", user_id)

                except Exception as e:
                    logger.error(f"Error creating behavior habit: {type(e).__name__}")
                    continue

            # Sort habits by confidence and recency
            behavior_habits = self._sort_habits_by_priority(behavior_habits)

            logger.info(f"Extracted {len(behavior_habits)} habits for user {user_id}")
            return behavior_habits

        except ImplicitAnalysisError:
            raise
        except Exception as e:
            logger.error(f"Habit analysis failed for user {user_id}: {type(e).__name__}")
            raise ImplicitAnalysisError("Habit analysis failed") from e

    def _validate_frequency_pattern(self, frequency_str: str) -> FrequencyPattern:
        """Validate and convert frequency pattern string.

        Args:
            frequency_str: Frequency pattern as string

        Returns:
            FrequencyPattern enum value
        """
        frequency_str = frequency_str.lower().strip()

        frequency_mapping = {
            "daily": FrequencyPattern.DAILY,
            "weekly": FrequencyPattern.WEEKLY,
            "monthly": FrequencyPattern.MONTHLY,
            "seasonal": FrequencyPattern.SEASONAL,
            "occasional": FrequencyPattern.OCCASIONAL,
            "event_triggered": FrequencyPattern.EVENT_TRIGGERED,
            "event-triggered": FrequencyPattern.EVENT_TRIGGERED,
        }

        return frequency_mapping.get(frequency_str, FrequencyPattern.OCCASIONAL)

    def _validate_confidence_level(self, confidence_level) -> int:
        """Return confidence level as integer, handling both string and numeric inputs.

        Args:
            confidence_level: Confidence level (string or numeric)

        Returns:
            Confidence level as integer (0-100)
        """
        # If it's already a number, return it as int
        if isinstance(confidence_level, (int, float)):
            return int(confidence_level)

        # If it's a string, convert common values to numbers
        if isinstance(confidence_level, str):
            confidence_str = confidence_level.lower().strip()
            if confidence_str in ["high", "높음"]:
                return 85
            elif confidence_str in ["medium", "중간"]:
                return 50
            elif confidence_str in ["low", "낮음"]:
                return 20
            else:
                # Try to parse as number
                try:
                    return int(float(confidence_str))
                except ValueError:
                    logger.warning(
                        f"Unknown confidence level: {confidence_level}, defaulting to medium"
                    )
                    return 50

        # Default fallback
        return 50

    def _determine_observation_dates(
        self, user_summaries: list[UserMemorySummary], supporting_summary_ids: list[str]
    ) -> tuple[datetime, datetime]:
        """Determine first and last observation dates for a habit.

        Args:
            user_summaries: List of user summaries
            supporting_summary_ids: IDs of summaries supporting the habit

        Returns:
            Tuple of (first_observed, last_observed) dates
        """

        # Find summaries that support this habit
        supporting_summaries = [
            summary for summary in user_summaries if summary.summary_id in supporting_summary_ids
        ]

        if not supporting_summaries:
            # Use all summaries if no specific supporting summaries found
            supporting_summaries = user_summaries

        if not supporting_summaries:
            current_time = datetime.now(UTC).replace(tzinfo=None)
            return current_time, current_time

        # Get date range from supporting summaries - normalize to naive datetimes
        timestamps = []
        for summary in supporting_summaries:
            ts = summary.timestamp
            # Convert to naive datetime if it's timezone-aware
            if ts.tzinfo is not None:
                ts = ts.replace(tzinfo=None)
            timestamps.append(ts)

        first_observed = min(timestamps)
        last_observed = max(timestamps)

        return first_observed, last_observed

    def _is_valid_habit(self, habit: BehaviorHabit) -> bool:
        """Validate a behavioral habit.

        Args:
            habit: Behavioral habit to validate

        Returns:
            True if valid, False otherwise
        """
        try:
            # Check required fields
            if not habit.habit_description or not habit.habit_description.strip():
                return False

            # Check time context
            if not habit.time_context or not habit.time_context.strip():
                return False

            # Check supporting summaries
            if not habit.specific_examples or len(habit.specific_examples) == 0:
                return False

            # Check specific examples
            if not habit.specific_examples or len(habit.specific_examples) == 0:
                return False

            # Check observation dates
            if habit.first_observed > habit.last_observed:
                return False

            return True

        except Exception as e:
            logger.error(f"Error validating habit: {type(e).__name__}")
            return False

    def _sort_habits_by_priority(self, habits: list[BehaviorHabit]) -> list[BehaviorHabit]:
        """Sort habits by confidence level and recency.

        Args:
            habits: List of habits to sort

        Returns:
            Sorted list of habits
        """

        def priority_score(habit: BehaviorHabit) -> tuple:
            # Confidence level score (0-100 scale)
            confidence_score = habit.confidence_level

            # Recency score (more recent = higher score)
            days_since_last = (utc_now_naive() - habit.last_observed).days
            recency_score = max(0, 365 - days_since_last)  # Max 365 days

            # Current habit bonus
            current_bonus = 100 if habit.is_current else 0

            return (confidence_score, recency_score + current_bonus, habit.last_observed)

        return sorted(habits, key=priority_score, reverse=True)
