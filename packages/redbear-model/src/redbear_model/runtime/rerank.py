"""Unified LangChain document reranking runtime."""

from __future__ import annotations

import asyncio
import time
from copy import deepcopy
from typing import Any

from langchain_core.callbacks import Callbacks
from langchain_core.documents import BaseDocumentCompressor, Document

from redbear_model.contracts import (
    ModelProvider,
    RerankCandidateView,
    RerankQuery,
    RerankScore,
    ResolvedModelConfig,
    TextEmbeddingContent,
)
from redbear_model.errors import UnsupportedModelProviderError
from redbear_model.providers.bedrock import (
    build_bedrock_rerank_params,
    load_bedrock_rerank_class,
)
from redbear_model.providers.dashscope import (
    DashScopeChannelClient,
    is_qwen3_vl_reranker,
    load_dashscope_rerank_class,
)
from redbear_model.providers.dashscope_multimodal_rerank import (
    DashScopeMultimodalRerankAdapter,
)
from redbear_model.telemetry import (
    ModelTelemetry,
    NoOpModelTelemetry,
    report_failure_safely,
)

_DEFAULT_JINA_RERANK_URL = "https://api.jina.ai/v1/rerank"
_JINA_PROVIDERS = {
    ModelProvider.XINFERENCE,
    ModelProvider.GPUSTACK,
    ModelProvider.SPEEDBEAR,
}


def _normalize_jina_rerank_url(base_url: str | None) -> str:
    if not base_url:
        return _DEFAULT_JINA_RERANK_URL
    url = base_url.rstrip("/")
    if url.endswith("/v1/rerank"):
        return url
    if url.endswith("/v1"):
        return f"{url}/rerank"
    return f"{url}/v1/rerank"


class _EndpointBoundSession:
    def __init__(self, session: Any, endpoint: str, timeout: float):
        self._session = session
        self._endpoint = endpoint
        self._timeout = timeout

    def post(self, _url: str, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", self._timeout)
        response = self._session.post(self._endpoint, **kwargs)
        response.raise_for_status()
        return response

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


def _load_jina_rerank_class():
    from langchain_community.document_compressors import JinaRerank

    return JinaRerank


class RedBearRerank(BaseDocumentCompressor):
    def __init__(
        self,
        config: ResolvedModelConfig,
        *,
        model: Any | None = None,
        owns_model: bool | None = None,
        telemetry: ModelTelemetry | None = None,
        multimodal_adapter: Any | None = None,
    ):
        object.__setattr__(self, "_config", config)
        object.__setattr__(self, "_telemetry", telemetry or NoOpModelTelemetry())
        object.__setattr__(
            self,
            "_owns_model",
            model is None if owns_model is None else owns_model,
        )
        object.__setattr__(self, "_closed", False)
        is_qwen3_vl = is_qwen3_vl_reranker(config)
        object.__setattr__(self, "_is_qwen3_vl", is_qwen3_vl)
        object.__setattr__(
            self,
            "_multimodal_adapter",
            multimodal_adapter
            if multimodal_adapter is not None
            else (DashScopeMultimodalRerankAdapter(config) if is_qwen3_vl else None),
        )
        object.__setattr__(
            self,
            "_model",
            model
            if model is not None
            else (None if is_qwen3_vl else self._create_model(config)),
        )

    def _create_model(self, config: ResolvedModelConfig):
        if config.provider in _JINA_PROVIDERS:
            if config.provider is ModelProvider.XINFERENCE and not config.base_url:
                raise ValueError("Xinference rerank requires a deployment URL")
            instance = _load_jina_rerank_class()(
                model=config.model_name,
                jina_api_key=config.api_key.get_secret_value(),
            )
            instance.session = _EndpointBoundSession(
                instance.session,
                _normalize_jina_rerank_url(config.base_url),
                config.runtime.timeout_s,
            )
            return instance
        if config.provider is ModelProvider.DASHSCOPE:
            instance = load_dashscope_rerank_class()(
                model=config.model_name,
                dashscope_api_key=config.api_key.get_secret_value(),
                **dict(config.provider_params),
            )
            if hasattr(instance, "model"):
                instance.model = config.model_name
            if config.is_legacy_channel:
                instance.client = DashScopeChannelClient(instance.client, config)
            return instance
        if config.provider is ModelProvider.BEDROCK:
            # Bedrock rerank is a separate service (bedrock-agent-runtime) keyed by
            # model ARN, not by model id — the params builder does that translation.
            return load_bedrock_rerank_class()(**build_bedrock_rerank_params(config))
        raise UnsupportedModelProviderError(config.provider.value)

    def compress_documents(
        self,
        documents: list[Document],
        query: str,
        callbacks: Callbacks | None = None,
        *,
        top_n: int | None = -1,
    ) -> list[Document]:
        compressed: list[Document] = []
        for result in self.rerank(documents, query, top_n=top_n):
            document = documents[result["index"]]
            copied = Document(
                page_content=document.page_content,
                metadata=deepcopy(document.metadata),
            )
            copied.metadata["relevance_score"] = result["relevance_score"]
            compressed.append(copied)
        return compressed

    def rerank(
        self,
        documents: list[str | Document | dict],
        query: str,
        *,
        top_n: int | None = -1,
    ) -> list[dict[str, Any]]:
        started = time.perf_counter()
        try:
            if not documents or top_n == 0:
                return []
            if self._is_qwen3_vl:
                views = [
                    RerankCandidateView(
                        chunk_index=index,
                        kind="text",
                        content=self._document_text(document),
                    )
                    for index, document in enumerate(documents)
                ]
                resolved_top_n = len(views) if top_n is None or top_n < 0 else top_n
                return [
                    {
                        "index": score.input_index,
                        "relevance_score": score.relevance_score,
                    }
                    for score in self.rerank_multimodal(
                        TextEmbeddingContent(text=query),
                        views,
                        top_n=resolved_top_n,
                    )
                ]
            if self._config.provider in {ModelProvider.BEDROCK, ModelProvider.XINFERENCE}:
                limit = len(documents) if top_n is None or top_n < 0 else top_n
                top_n = min(limit, len(documents))
                if self._config.provider is ModelProvider.BEDROCK:
                    top_n = min(top_n, 1000)
            return self._model.rerank(
                documents=documents,
                query=query,
                top_n=top_n,
            )
        except Exception as exc:
            report_failure_safely(
                self._telemetry,
                self._config,
                operation="rerank",
                exc=exc,
                started_at=started,
            )
            raise

    @staticmethod
    def _document_text(document: str | Document | dict) -> str:
        if isinstance(document, str):
            return document
        if isinstance(document, Document):
            return document.page_content
        for key in ("text", "page_content"):
            value = document.get(key)
            if isinstance(value, str):
                return value
        raise ValueError("qwen3-vl text rerank documents require text content")

    def rerank_multimodal(
        self,
        query: RerankQuery,
        views: list[RerankCandidateView] | tuple[RerankCandidateView, ...],
        *,
        top_n: int,
    ) -> list[RerankScore]:
        if not self._is_qwen3_vl or self._multimodal_adapter is None:
            raise NotImplementedError(
                f"Multimodal rerank is not supported by {self._config.model_name}"
            )
        return self._multimodal_adapter.rerank(query, views, top_n=top_n)

    async def arerank_multimodal(
        self,
        query: RerankQuery,
        views: list[RerankCandidateView] | tuple[RerankCandidateView, ...],
        *,
        top_n: int,
    ) -> list[RerankScore]:
        return await asyncio.to_thread(
            self.rerank_multimodal,
            query,
            views,
            top_n=top_n,
        )

    def _close_target(self):
        close = getattr(self._model, "close", None)
        if callable(close):
            return close
        session = (
            getattr(self._model, "client", None)
            if self._config.provider is ModelProvider.BEDROCK
            else getattr(self._model, "session", None)
        )
        close = getattr(session, "close", None)
        return close if callable(close) else None

    def close(self) -> None:
        if self._closed:
            return
        if self._owns_model:
            close = self._close_target()
            if close is not None:
                close()
        object.__setattr__(self, "_closed", True)

    async def aclose(self) -> None:
        if self._closed:
            return
        if self._owns_model:
            aclose = getattr(self._model, "aclose", None)
            if callable(aclose):
                await aclose()
            else:
                close = self._close_target()
                if close is not None:
                    await asyncio.to_thread(close)
        object.__setattr__(self, "_closed", True)
