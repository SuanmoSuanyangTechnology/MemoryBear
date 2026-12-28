"""Unified text and multimodal embedding runtime."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from langchain_core.embeddings import Embeddings

from redbear_model.contracts import (
    EmbeddingContent,
    EmbeddingPurpose,
    EmbeddingRequest,
    EmbeddingResult,
    ModelProvider,
    ResolvedModelConfig,
    TextEmbeddingContent,
)
from redbear_model.errors import InvalidProviderResponseError, UnsupportedModelProviderError
from redbear_model.providers.bedrock import (
    build_bedrock_params,
    embed_bedrock_nova,
    is_bedrock_nova_embedding,
    load_bedrock_embedding_class,
)
from redbear_model.providers.dashscope import (
    DashScopeChannelClient,
    is_qwen3_vl_embedding,
    load_dashscope_embedding_class,
)
from redbear_model.providers.dashscope_multimodal_embedding import (
    DashScopeMultimodalEmbeddingAdapter,
)
from redbear_model.providers.ollama import (
    build_ollama_params,
    load_ollama_embedding_class,
)
from redbear_model.providers.openai import (
    OPENAI_EMBEDDING_PROVIDERS,
    build_openai_embedding_params,
    load_openai_embedding_class,
)
from redbear_model.providers.volcengine import build_ark_client
from redbear_model.telemetry import (
    ModelTelemetry,
    NoOpModelTelemetry,
    report_failure_safely,
)

from .client_pool import ModelClientPool


class RedBearEmbeddings(Embeddings):
    def __init__(
        self,
        config: ResolvedModelConfig,
        *,
        model: Any | None = None,
        telemetry: ModelTelemetry | None = None,
        client_pool: ModelClientPool | None = None,
        multimodal_adapter: Any | None = None,
    ):
        self._config = config
        self._telemetry = telemetry or NoOpModelTelemetry()
        self._client_pool = client_pool or ModelClientPool(config.runtime)
        self._owns_pool = client_pool is None
        self._is_volcano = config.provider is ModelProvider.VOLCANO
        self._is_qwen3_vl = is_qwen3_vl_embedding(config)
        self._multimodal_adapter = (
            multimodal_adapter
            if multimodal_adapter is not None
            else (
                DashScopeMultimodalEmbeddingAdapter(config)
                if self._is_qwen3_vl
                else None
            )
        )
        self._owns_provider_client = model is None and self._is_volcano
        self._closed = False
        if model is not None:
            self._model = model
            self._client = None
            self._is_volcano = False
        elif self._is_qwen3_vl:
            self._model = None
            self._client = None
        elif self._is_volcano:
            self._model = None
            self._client = build_ark_client(config)
        else:
            self._model = self._create_model(config)
            self._client = (
                self._model.client if config.provider is ModelProvider.BEDROCK else None
            )
            self._owns_provider_client = self._client is not None

    def _create_model(self, config: ResolvedModelConfig):
        if config.provider in OPENAI_EMBEDDING_PROVIDERS or (
            config.provider is ModelProvider.DASHSCOPE and config.protocol == "openai"
        ):
            clients = self._client_pool.get_http_clients(protocol=config.protocol)
            params = build_openai_embedding_params(config, clients)
            params["chunk_size"] = config.runtime.embedding_batch_size
            return load_openai_embedding_class()(**params)
        if config.provider is ModelProvider.DASHSCOPE:
            embeddings = load_dashscope_embedding_class()
            if config.is_legacy_channel:
                from dashscope import TextEmbedding

                # 普通构造器会写 dashscope.api_key。复用原分批、重试和解析，仅注入请求客户端。
                return embeddings.model_construct(
                    model=config.model_name,
                    client=DashScopeChannelClient(TextEmbedding, config),
                    max_retries=config.runtime.max_retries,
                )
            return embeddings(
                model=config.model_name,
                dashscope_api_key=config.api_key.get_secret_value(),
                max_retries=config.runtime.max_retries,
            )
        if config.provider is ModelProvider.OLLAMA:
            return load_ollama_embedding_class()(**build_ollama_params(config))
        if config.provider is ModelProvider.BEDROCK:
            return load_bedrock_embedding_class()(**build_bedrock_params(config))
        raise UnsupportedModelProviderError(config.provider.value)

    def _observe(self, operation: str, call):
        started = time.perf_counter()
        try:
            return call()
        except Exception as exc:
            report_failure_safely(
                self._telemetry,
                self._config,
                operation=operation,
                exc=exc,
                started_at=started,
            )
            raise

    async def _observe_async(self, operation: str, call):
        started = time.perf_counter()
        try:
            return await call()
        except Exception as exc:
            report_failure_safely(
                self._telemetry,
                self._config,
                operation=operation,
                exc=exc,
                started_at=started,
            )
            raise

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if self._is_qwen3_vl:
            return [
                list(
                    self.embed_contents(
                        EmbeddingRequest(
                            purpose=EmbeddingPurpose.INDEX,
                            contents=(TextEmbeddingContent(text=text),),
                        )
                    ).vector
                )
                for text in texts
            ]
        if self._is_volcano:
            return [self.embed_text(text, encoding_format="float") for text in texts]
        return self._observe(
            "embed_documents",
            lambda: self._model.embed_documents(texts),
        )

    def embed_query(self, text: str) -> list[float]:
        if self._is_qwen3_vl:
            return list(
                self.embed_contents(
                    EmbeddingRequest(
                        purpose=EmbeddingPurpose.RETRIEVAL,
                        contents=(TextEmbeddingContent(text=text),),
                    )
                ).vector
            )
        if self._is_volcano:
            result = self.embed_documents([text])
            return result[0] if result else []
        return self._observe("embed_query", lambda: self._model.embed_query(text))

    async def aembed_text_batch(self, texts: list[str]) -> tuple[list[list[float]], int]:
        """LangChain 展平后会丢弃 index 与实耗，在原始文本批次上核对。"""
        if self._model is None:
            raise UnsupportedModelProviderError(self._config.provider.value)
        result = await self._model.async_client.create(
            input=texts,
            model=self._config.model_name,
            encoding_format="float",
        )
        rows = sorted(result.data, key=lambda row: row.index)
        if [row.index for row in rows] != list(range(len(texts))):
            raise InvalidProviderResponseError("embedding", "invalid vector indices")
        tokens = getattr(result.usage, "prompt_tokens", None)
        return [row.embedding for row in rows], tokens if type(tokens) is int and tokens > 0 else 0

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        if self._config.text_embeddings:
            vectors, _ = await self.aembed_text_batch(texts)
            return vectors
        if self._is_qwen3_vl or self._is_volcano:
            return await asyncio.to_thread(self.embed_documents, texts)
        return await self._observe_async(
            "aembed_documents",
            lambda: self._model.aembed_documents(texts),
        )

    async def aembed_query(self, text: str) -> list[float]:
        if self._is_qwen3_vl or self._is_volcano:
            return await asyncio.to_thread(self.embed_query, text)
        return await self._observe_async(
            "aembed_query",
            lambda: self._model.aembed_query(text),
        )

    def embed_multimodal(
        self,
        contents: list[dict[str, Any]],
        **kwargs: Any,
    ) -> list[list[float]]:
        if not self._is_volcano:
            raise NotImplementedError(
                f"Multimodal embeddings are not supported by {self._config.provider.value}"
            )

        def invoke():
            response = self._client.multimodal_embeddings.create(
                model=self._config.model_name,
                input=contents,
                **kwargs,
            )
            return [response.data.embedding]

        return self._observe("embed_multimodal", invoke)

    async def aembed_multimodal(
        self,
        contents: list[dict[str, Any]],
        **kwargs: Any,
    ) -> list[list[float]]:
        return await asyncio.to_thread(self.embed_multimodal, contents, **kwargs)

    def embed_contents(self, request: EmbeddingRequest) -> EmbeddingResult:
        if not self._is_qwen3_vl or self._multimodal_adapter is None:
            raise NotImplementedError(
                f"Structured embedding contents are not supported by {self._config.model_name}"
            )
        return self._observe(
            "embed_contents",
            lambda: self._multimodal_adapter.embed(request),
        )

    async def aembed_contents(self, request: EmbeddingRequest) -> EmbeddingResult:
        return await asyncio.to_thread(self.embed_contents, request)

    def embed_nova(self, content: EmbeddingContent, purpose: EmbeddingPurpose) -> list[float]:
        if not is_bedrock_nova_embedding(self._config):
            raise UnsupportedModelProviderError(self._config.provider.value)
        return self._observe(
            "embed_nova",
            lambda: embed_bedrock_nova(
                self._model.client, self._config.model_name, content, purpose
            ),
        )

    def embed_text(self, text: str, **kwargs: Any) -> list[float]:
        if not self._is_volcano:
            return self.embed_query(text)
        result = self.embed_multimodal(
            [{"type": "text", "text": text}],
            **kwargs,
        )
        return result[0] if result else []

    def embed_image(self, image_url: str, **kwargs: Any) -> list[float]:
        result = self.embed_multimodal(
            [{"type": "image_url", "image_url": {"url": image_url}}],
            **kwargs,
        )
        return result[0] if result else []

    def embed_video(self, video_url: str, **kwargs: Any) -> list[float]:
        result = self.embed_multimodal(
            [{"type": "video_url", "video_url": {"url": video_url}}],
            **kwargs,
        )
        return result[0] if result else []

    def embed_batch(
        self,
        items: list[str | dict[str, Any]],
        **kwargs: Any,
    ) -> list[list[float]]:
        if all(isinstance(item, str) for item in items):
            if self._is_volcano:
                options = {"encoding_format": "float", **kwargs}
                return [self.embed_text(str(item), **options) for item in items]
            return self.embed_documents([str(item) for item in items])
        contents = [
            {"type": "text", "text": item} if isinstance(item, str) else item
            for item in items
        ]
        return self.embed_multimodal(contents, **kwargs)

    def is_multimodal_supported(self) -> bool:
        return self._is_qwen3_vl or self._is_volcano

    def get_provider(self) -> str:
        return self._config.provider.value

    def close(self) -> None:
        if self._closed:
            return
        if self._owns_provider_client:
            close = getattr(self._client, "close", None)
            if callable(close):
                close()
        if self._owns_pool:
            self._client_pool.close()
        self._closed = True

    async def aclose(self) -> None:
        if self._closed:
            return
        if self._owns_provider_client:
            aclose = getattr(self._client, "aclose", None)
            if callable(aclose):
                await aclose()
            else:
                close = getattr(self._client, "close", None)
                if callable(close):
                    await asyncio.to_thread(close)
        if self._owns_pool:
            await self._client_pool.aclose()
        self._closed = True


RedBearMultimodalEmbeddings = RedBearEmbeddings
