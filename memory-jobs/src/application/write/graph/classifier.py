"""Statement three-way classifier (API parity, blocking HTTP).

Three self-hosted small models (GPUStack ``/v1/rerank``) fill
``statement_type`` / ``temporal_type`` / ``has_unsolved_reference`` for one
statement. Any unavailable/timeout/invalid result degrades that *whole* row to
the fallback LLM prompt; the fallback result is validated with the same map.

Ported from ``api/app/core/memory/storage_services/extraction_engine/steps/
statement_classification.py`` to synchronous httpx for the threads worker.
"""

from __future__ import annotations

import json
import logging
import math
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx
from pydantic import BaseModel

from src.application.write.graph.extraction_schemas import (
    _FallbackClassificationResponse,
)

logger = logging.getLogger(__name__)


class ClassificationError(RuntimeError):
    """Small models unavailable/invalid or fallback LLM rejected."""


class StatementClassification(BaseModel):
    """One statement's three classification fields."""

    statement_type: str = "FACT"
    temporal_type: str = "STATIC"
    has_unsolved_reference: bool = False


_TEMPORAL_TEXT_MAP = {"动态": "DYNAMIC", "静态": "STATIC", "非时间": "ATEMPORAL"}
_TYPE_TEXT_MAP = {"观点": "OPINION", "其他": "OTHER", "事实": "FACT"}
_REF_TEXT_MAP = {"存在未解析指代": True, "无未解析指代": False}

_STATEMENT_TYPE_VALUES = ("FACT", "OPINION", "OTHER")
_TEMPORAL_TYPE_VALUES = ("STATIC", "DYNAMIC", "ATEMPORAL")


class StatementClassifier:
    """Small models first; a per-statement failure falls back to the LLM."""

    def __init__(
        self,
        *,
        bert_url: str,
        statement_type_api_key: str,
        statement_type_model: str,
        temporal_type_api_key: str,
        temporal_type_model: str,
        unsolved_reference_api_key: str,
        unsolved_reference_model: str,
        timeout_seconds: float,
    ) -> None:
        self._url = bert_url
        self._statement_type_api_key = statement_type_api_key
        self._statement_type_model = statement_type_model
        self._temporal_type_api_key = temporal_type_api_key
        self._temporal_type_model = temporal_type_model
        self._unsolved_reference_api_key = unsolved_reference_api_key
        self._unsolved_reference_model = unsolved_reference_model
        self._timeout = timeout_seconds
        self._available = bool(bert_url)

    def _score_one(
        self,
        *,
        model: str,
        api_key: str,
        statement_text: str,
    ) -> tuple[str, float]:
        if not self._available or not api_key or not model:
            raise ClassificationError(f"classifier unavailable: {model}")
        payload = {"model": model, "query": statement_text, "top_n": 3}
        try:
            with httpx.Client(timeout=self._timeout, trust_env=False) as client:
                response = client.post(
                    self._url,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
        except httpx.HTTPError as exc:
            raise ClassificationError(
                f"classifier request failed: {model}: {exc}"
            ) from None
        if response.status_code < 200 or response.status_code >= 300:
            raise ClassificationError(f"classifier HTTP {response.status_code}: {model}")
        try:
            data = response.json()
        except Exception:
            raise ClassificationError(
                f"classifier response not JSON: {model}"
            ) from None
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list) or not results:
            raise ClassificationError(f"classifier empty results: {model}")

        top: str | None = None
        top_score = -1.0
        for item in results:
            if not isinstance(item, dict):
                continue
            score = item.get("relevance_score")
            if isinstance(score, bool) or not isinstance(score, (int, float)):
                continue
            score = float(score)
            if not math.isfinite(score) or score < 0 or score > 1:
                continue
            doc = item.get("document")
            text = doc.get("text") if isinstance(doc, dict) else None
            if not isinstance(text, str) or not text.strip():
                continue
            if score > top_score:
                top_score = score
                top = text
        if top is None:
            raise ClassificationError(f"classifier invalid results: {model}")
        return top.strip(), top_score

    def classify_with_small_models(
        self, statement_text: str
    ) -> StatementClassification:
        def _type() -> str:
            text, _ = self._score_one(
                model=self._statement_type_model,
                api_key=self._statement_type_api_key,
                statement_text=statement_text,
            )
            label = _TYPE_TEXT_MAP.get(text)
            if label is None:
                raise ClassificationError(f"unmapped type label: {text!r}")
            return label

        def _temporal() -> str:
            text, _ = self._score_one(
                model=self._temporal_type_model,
                api_key=self._temporal_type_api_key,
                statement_text=statement_text,
            )
            label = _TEMPORAL_TEXT_MAP.get(text)
            if label is None:
                raise ClassificationError(f"unmapped temporal label: {text!r}")
            return label

        def _ref() -> bool:
            text, _ = self._score_one(
                model=self._unsolved_reference_model,
                api_key=self._unsolved_reference_api_key,
                statement_text=statement_text,
            )
            label = _REF_TEXT_MAP.get(text)
            if label is None:
                raise ClassificationError(f"unmapped reference label: {text!r}")
            return label

        # API parity: the three small-model requests run concurrently; the
        # first failure degrades the whole statement to the LLM fallback.
        tasks = (_type, _temporal, _ref)
        executor = ThreadPoolExecutor(
            max_workers=3, thread_name_prefix="statement-classifier"
        )
        futures = [executor.submit(task) for task in tasks]
        results: list[object] = [None, None, None]
        index = {future: position for position, future in enumerate(futures)}
        try:
            for future in as_completed(futures):
                results[index[future]] = future.result()
        except BaseException:
            for future in futures:
                future.cancel()
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=True)
        stmt_type, temporal_type, has_ref = results
        return StatementClassification(
            statement_type=stmt_type,  # type: ignore[arg-type]
            temporal_type=temporal_type,  # type: ignore[arg-type]
            has_unsolved_reference=has_ref,  # type: ignore[arg-type]
        )

    def classify_with_fallback_llm(
        self,
        statement_text: str,
        llm_client,
        language: str,
        render_prompt,
    ) -> StatementClassification:
        prompt = render_prompt(
            "statement_classification_fallback",
            input_json=json.dumps(
                {"statement_text": statement_text}, ensure_ascii=False
            ),
            language=language,
        )
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a statement classifier. Output only valid JSON "
                    "with exactly three fields per the schema."
                ),
            },
            {"role": "user", "content": prompt},
        ]
        parsed = llm_client.call_structured(messages, _FallbackClassificationResponse)
        stmt_type = (getattr(parsed, "statement_type", "") or "").strip().upper()
        temporal_type = (getattr(parsed, "temporal_type", "") or "").strip().upper()
        if stmt_type not in _STATEMENT_TYPE_VALUES:
            raise ClassificationError(
                f"fallback LLM invalid statement_type: {stmt_type!r}"
            )
        if temporal_type not in _TEMPORAL_TYPE_VALUES:
            raise ClassificationError(
                f"fallback LLM invalid temporal_type: {temporal_type!r}"
            )
        if not isinstance(getattr(parsed, "has_unsolved_reference", None), bool):
            raise ClassificationError("fallback LLM invalid has_unsolved_reference")
        return StatementClassification(
            statement_type=stmt_type,
            temporal_type=temporal_type,
            has_unsolved_reference=parsed.has_unsolved_reference,
        )

    def classify(
        self,
        statement_text: str,
        llm_client,
        language: str,
        render_prompt,
    ) -> StatementClassification:
        try:
            return self.classify_with_small_models(statement_text)
        except Exception:
            logger.info("statement small-model classifier unavailable, using LLM fallback")
        try:
            return self.classify_with_fallback_llm(
                statement_text, llm_client, language, render_prompt
            )
        except ClassificationError as exc:
            raise ClassificationError(
                f"statement classification failed (small models + fallback LLM): {exc}"
            ) from exc


__all__ = [
    "ClassificationError",
    "StatementClassification",
    "StatementClassifier",
]