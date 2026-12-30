"""Preference Analyzer for Implicit Memory System

This module implements LLM-based preference extraction from user memory summaries.
It identifies implicit preferences, consolidates similar preferences, and calculates
confidence scores based on evidence strength.
"""

import logging
from typing import Any

from pydantic import BaseModel, Field

from src.application.implicit_emotions.model import ImplicitAnalysisError, ImplicitMemoryLLMClient
from src.application.implicit_emotions.schemas import (
    PreferenceTag,
    UserMemorySummary,
)
from src.domain.shared.clock import utc_now_naive

logger = logging.getLogger(__name__)


class PreferenceAnalysisResponse(BaseModel):
    """Response model for preference analysis."""

    preferences: list[dict[str, Any]] = Field(default_factory=list)


class PreferenceAnalyzer:
    """Analyzes user memory summaries to extract implicit preferences."""

    def __init__(self, llm: ImplicitMemoryLLMClient) -> None:
        self._llm_client = llm

    def analyze_preferences(
        self,
        user_id: str,
        user_summaries: list[UserMemorySummary],
    ) -> list[PreferenceTag]:
        """Analyze user summaries to extract preferences.

        Args:
            user_id: Target user ID
            user_summaries: List of user-specific memory summaries

        Returns:
            List of extracted preference tags

        Raises:
            ImplicitAnalysisError: If LLM analysis fails
        """
        if not user_summaries:
            logger.warning(f"No summaries provided for user {user_id}")
            return []

        try:
            logger.info(
                f"Analyzing preferences for user {user_id} with {len(user_summaries)} summaries"
            )

            # Use the LLM client wrapper for analysis
            response = self._llm_client.analyze_preferences(
                user_summaries=user_summaries,
                user_id=user_id,
            )

            # Convert to PreferenceTag objects
            preference_tags = []
            current_time = utc_now_naive()

            for pref_data in response.get("preferences", []):
                try:
                    # Extract conversation references from summaries
                    conversation_refs = [s.summary_id for s in user_summaries]

                    preference_tag = PreferenceTag(
                        tag_name=pref_data.get("tag_name", ""),
                        confidence_score=float(pref_data.get("confidence_score", 0.0)),
                        supporting_evidence=pref_data.get("supporting_evidence", []),
                        context_details=pref_data.get("context_details", ""),
                        category=pref_data.get("category"),
                        conversation_references=conversation_refs,
                        created_at=current_time,
                        updated_at=current_time,
                    )

                    # Validate preference tag
                    if self._is_valid_preference(preference_tag):
                        preference_tags.append(preference_tag)
                    else:
                        logger.warning("Invalid preference tag skipped user=%s", user_id)

                except Exception as e:
                    logger.error(f"Error creating preference tag: {type(e).__name__}")
                    continue

            logger.info(f"Extracted {len(preference_tags)} preferences for user {user_id}")
            return preference_tags

        except ImplicitAnalysisError:
            raise
        except Exception as e:
            logger.error(f"Preference analysis failed for user {user_id}: {type(e).__name__}")
            raise ImplicitAnalysisError("Preference analysis failed") from e

    def _is_valid_preference(self, preference: PreferenceTag) -> bool:
        """Validate a preference tag.

        Args:
            preference: Preference tag to validate

        Returns:
            True if valid, False otherwise
        """
        try:
            # Check required fields
            if not preference.tag_name or not preference.tag_name.strip():
                return False

            # Check confidence score range
            if not (0.0 <= preference.confidence_score <= 1.0):
                return False

            # Check supporting evidence
            if not preference.supporting_evidence or len(preference.supporting_evidence) == 0:
                return False

            # Check context details
            if not preference.context_details or not preference.context_details.strip():
                return False

            return True

        except Exception as e:
            logger.error(f"Error validating preference: {type(e).__name__}")
            return False
