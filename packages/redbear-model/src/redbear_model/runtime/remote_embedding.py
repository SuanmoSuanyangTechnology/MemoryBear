"""Embedding runtime over the model-service invoke seam.

The in-process :class:`~redbear_model.runtime.embedding.RedBearEmbeddings`
needs a decrypted provider credential (``ResolvedModelConfig.api_key``). Hosts
that must not hold credentials — the API's remote mode and ``memory-jobs`` —
name a configuration and a tenant instead, and the model service decrypts,
routes and bills. This class is the langchain ``Embeddings`` shape of that
seam, the embedding twin of :class:`RemoteRedBearChatModel`.

It is stateless and does not retry: ``transport`` owns the connection pool and
``target`` owns attribution, and both may be zero-arg callables so a caller can
resolve them lazily (the worker's pool must survive a fork).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from langchain_core.embeddings import Embeddings

from redbear_model.contracts import ModelType
from redbear_model.errors import (
    RemoteInvokeProtocolError,
    RemoteInvokeUnavailableError,
)
from redbear_model.runtime.remote import (
    AsyncInvokeTransport,
    InvokeRequest,
    InvokeTarget,
    SyncInvokeTransport,
)


class RemoteRedBearEmbeddings(Embeddings):
    """Blocking/async text embeddings through ``POST /internal/v1/invoke``.

    Blank documents are never sent: the model service rejects a batch that
    contains one (``input must not contain blank entries``), so a single blank
    would fail the whole call. Their slots come back as the empty vector, the
    same "no vector" sentinel ``embed_query`` already returns, so results stay
    aligned with the input positions.
    """

    def __init__(
        self,
        config_id: str | UUID,
        *,
        transport: Any | None = None,
        target: Any | None = None,
    ) -> None:
        if transport is None or target is None:
            raise ValueError(
                "remote embeddings need an invoke transport and an attribution target"
            )
        self.config_id = str(UUID(str(config_id)))
        # Non-field state resolved per call, mirroring the remote chat adapter:
        # a callable is evaluated at call time, not at construction time.
        object.__setattr__(self, "_transport", transport)
        object.__setattr__(self, "_target", target)

    def _resolve(self, name: str) -> Any:
        value = getattr(self, name, None)
        return value() if callable(value) else value

    def _invoke_transport(self, expected: type) -> Any:
        transport = self._resolve("_transport")
        if transport is None:
            raise RemoteInvokeUnavailableError(
                "remote embeddings have no invoke transport configured"
            )
        if not isinstance(transport, expected):
            raise RemoteInvokeUnavailableError(
                f"remote embeddings need a {expected.__name__}, "
                f"got {type(transport).__name__}"
            )
        return transport

    def _invoke_target(self) -> InvokeTarget:
        target = self._resolve("_target")
        if not isinstance(target, InvokeTarget):
            raise RemoteInvokeUnavailableError(
                "remote embeddings have no invoke target configured"
            )
        return target

    def _request(self, texts: Sequence[str], purpose: str) -> InvokeRequest:
        return InvokeRequest(
            config_id=UUID(self.config_id),
            type=ModelType.EMBEDDING,
            params={"input": list(texts), "purpose": purpose},
            stream=False,
        )

    @staticmethod
    def _vectors(data: Any, *, expected: int) -> list[list[float]]:
        vectors = data.get("vectors") if isinstance(data, dict) else None
        if not isinstance(vectors, list) or len(vectors) != expected:
            count = len(vectors) if isinstance(vectors, list) else "no"
            raise RemoteInvokeProtocolError(
                f"embedding result shape mismatch: expected {expected} vectors, "
                f"got {count}"
            )
        return [[float(value) for value in vector] for vector in vectors]

    @staticmethod
    def _non_blank(texts: Sequence[str]) -> tuple[list[str], list[int]]:
        """Split out the embeddable texts and remember their input positions.

        A blank entry would make the model service reject the whole batch
        (``input must not contain blank entries``), so blanks are dropped here
        and their positions keep the scatter aligned with the caller's list.
        """

        kept: list[str] = []
        positions: list[int] = []
        for position, text in enumerate(texts):
            if text.strip():
                kept.append(text)
                positions.append(position)
        return kept, positions

    @staticmethod
    def _scatter(
        vectors: list[list[float]], positions: list[int], size: int
    ) -> list[list[float]]:
        """Put provider vectors back at their input positions.

        A position that was not sent keeps the empty vector: the callers in
        this repository already read a falsy vector as "no embedding"
        (``embed_query`` returns ``[]`` on the same condition).
        """

        scattered: list[list[float]] = [[] for _ in range(size)]
        for vector, position in zip(vectors, positions):
            scattered[position] = vector
        return scattered

    def embed_documents(self, texts: list[str], *, purpose: str = "index") -> list[list[float]]:
        items = [str(text) for text in texts]
        if not items:
            return []
        kept, positions = self._non_blank(items)
        if not kept:
            return [[] for _ in items]
        transport = self._invoke_transport(SyncInvokeTransport)
        data = transport.call(self._request(kept, purpose), self._invoke_target())
        return self._scatter(
            self._vectors(data, expected=len(kept)), positions, len(items)
        )

    def embed_query(self, text: str) -> list[float]:
        vectors = self.embed_documents([text], purpose="retrieval")
        return vectors[0] if vectors and vectors[0] else []

    async def aembed_documents(self, texts: list[str], *, purpose: str = "index") -> list[list[float]]:
        items = [str(text) for text in texts]
        if not items:
            return []
        kept, positions = self._non_blank(items)
        if not kept:
            return [[] for _ in items]
        transport = self._invoke_transport(AsyncInvokeTransport)
        data = await transport.call(self._request(kept, purpose), self._invoke_target())
        return self._scatter(
            self._vectors(data, expected=len(kept)), positions, len(items)
        )

    async def aembed_query(self, text: str) -> list[float]:
        vectors = await self.aembed_documents([text], purpose="retrieval")
        return vectors[0] if vectors and vectors[0] else []


__all__ = ["RemoteRedBearEmbeddings"]
