import logging
from dataclasses import dataclass
from typing import Callable

from app.core.memory.exceptions import (
    MemoryModelType,
    MemoryRetrievalBusinessError,
    MemoryRetrievalStage,
)
from app.core.memory.prompt import prompt_manager
from app.core.models import RedBearLLM
from app.core.models.llm import StructResponse


@dataclass(frozen=True, slots=True)
class SummaryOutcome:
    """Keep the answer's original fallback separate from model-generated text."""

    answer_text: str
    generated_summary: str | None = None


logger = logging.getLogger(__name__)


class RetrievalSummaryProcessor:
    @staticmethod
    async def summary(
        query,
        content: str,
        memory_l0_str: str,
        llm_client: RedBearLLM,
        on_error: Callable[[MemoryRetrievalBusinessError], None] | None = None,
    ) -> SummaryOutcome:
        """Return the original answer and the successful summary, if available."""
        system_prompt = prompt_manager.render(
            name="retrieval_summary"
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user",
             "content": f"<query>{query}</query>"
                        f"<content>{content}{memory_l0_str}</content>"},
        ]

        try:
            response = await llm_client.ainvoke(
                messages,
                config={"callbacks": []}
            )
        except Exception as e:  # noqa: BLE001 - 保留总结器原有的失败回退
            failure = MemoryRetrievalBusinessError.model_call_failed(
                MemoryRetrievalStage.SUMMARY, e, model_type=MemoryModelType.LLM,
            )
            logger.error(
                "Retrieval summary failed: code=%s error=%s",
                failure.code,
                type(e).__name__,
            )
            if on_error is not None:
                on_error(failure)
            return SummaryOutcome(answer_text=content)

        try:
            summary = StructResponse.extract_text(response)
        except Exception as e:  # noqa: BLE001 - 保留总结器原有的失败回退
            failure = MemoryRetrievalBusinessError.structured_result_parse_failed(
                MemoryRetrievalStage.SUMMARY, e, model_type=MemoryModelType.LLM,
            )
            logger.error(
                "Retrieval summary failed: code=%s error=%s",
                failure.code,
                type(e).__name__,
            )
            if on_error is not None:
                on_error(failure)
            return SummaryOutcome(answer_text=content)
        return SummaryOutcome(
            answer_text=summary,
            generated_summary=summary if isinstance(summary, str) and summary.strip() else None,
        )

    @staticmethod
    async def verify(query, content: str, llm_client: RedBearLLM):
        return
