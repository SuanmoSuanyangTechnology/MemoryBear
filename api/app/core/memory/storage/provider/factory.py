from __future__ import annotations

import asyncio
import logging
from typing import ClassVar, Self

from app.core.config import settings
from app.core.memory.storage.enums import (
    BackendType,
    MemoryNodeLabel,
    MemoryNodeType,
    StorageBackendType,
)
from app.core.memory.storage.provider.base import BaseClient

logger = logging.getLogger(__name__)


class BackendFactory:
    BACKENDS: ClassVar[dict[BackendType, type[BaseClient]]] = {}
    FANOUTS: ClassVar[dict[StorageBackendType, list[BackendType]]] = {
        StorageBackendType.GRAPH_NODE: [BackendType.ELASTIC],
        StorageBackendType.TEXT_NODE: [BackendType.ELASTIC],
        StorageBackendType.VECTOR_NODE: [BackendType.ELASTIC],
    }

    _WRITE_DIMENSIONS = frozenset(
        {
            StorageBackendType.GRAPH_MAIN_WRITE,
            StorageBackendType.TEXT_MAIN_WRITE,
            StorageBackendType.VECTOR_MAIN_WRITE,
        }
    )
    _READ_DIMENSIONS = frozenset(
        {
            StorageBackendType.GRAPH_MAIN_READ,
            StorageBackendType.TEXT_MAIN_READ,
            StorageBackendType.VECTOR_MAIN_READ,
        }
    )

    _FANOUT_DIMENSIONS = frozenset(
        {
            StorageBackendType.GRAPH_NODE,
            StorageBackendType.TEXT_NODE,
            StorageBackendType.VECTOR_NODE,
        }
    )

    #: 只存在于独立 ES 索引、没有 Neo4j 投影的标签。RAG 记忆空间的写入只落在
    #: ``rag_memory_current``，读取不能跟随 ``MEMORY_READ_BACKEND`` 切到 Neo4j，
    #: 否则设置 MEMORY_READ_BACKEND=NEO4J 时 RAG 召回会静默查空索引。
    ELASTIC_ONLY_LABELS: ClassVar[frozenset[str]] = frozenset(
        {MemoryNodeType.RAG_MEMORY.value}
    )

    def __init__(self) -> None:
        self._clients: dict[BackendType, BaseClient] = {}
        self._lock = asyncio.Lock()
        self._read_backend: BackendType = BackendType.ELASTIC

    @staticmethod
    def _resolve_read_backend() -> BackendType:
        """Resolve the read backend from the ``MEMORY_READ_BACKEND`` setting.

        The setting is normalized (stripped and upper-cased) at load time in
        :class:`~app.core.config.Settings`, so the value is matched directly
        against :class:`BackendType` here.

        :return: the backend used by :meth:`get_read_client`.
        :raises ValueError: if the configured value is not a known backend.
        """
        raw = settings.MEMORY_READ_BACKEND
        try:
            return BackendType(raw)
        except ValueError:
            valid = ", ".join(member.value for member in BackendType)
            raise ValueError(
                f"Invalid MEMORY_READ_BACKEND {raw!r}; "
                f"expected one of: {valid}"
            ) from None

    @classmethod
    async def create(cls) -> Self:
        factory = cls()
        await factory.initialize()
        return factory

    @classmethod
    async def create_graph_write_only(cls) -> Self:
        """Create an isolated factory containing only the Neo4j write client."""
        cls._ensure_builtin_backends_registered()
        client_type = cls.BACKENDS.get(BackendType.NEO4J)
        if client_type is None:
            raise RuntimeError("Backend NEO4J is not registered")

        factory = cls()
        factory._clients[BackendType.NEO4J] = await client_type.create()
        return factory

    @classmethod
    def register(cls, name: BackendType, obj: type[BaseClient]) -> None:
        cls.BACKENDS[name] = obj

    @classmethod
    def _ensure_builtin_backends_registered(cls) -> None:
        # Provider packages also self-register. These lazy imports make factory
        # startup deterministic without creating an import cycle at module load.
        if BackendType.NEO4J not in cls.BACKENDS:
            from app.core.memory.storage.provider.neo4j.client import Neo4jClient

            cls.BACKENDS.setdefault(BackendType.NEO4J, Neo4jClient)
        if BackendType.ELASTIC not in cls.BACKENDS:
            from app.core.memory.storage.provider.elasticsearch.client import (
                ElasticClient,
            )

            cls.BACKENDS.setdefault(BackendType.ELASTIC, ElasticClient)
        if BackendType.QDRANT not in cls.BACKENDS and cls.qdrant_enabled():
            from app.core.memory.storage.provider.qdrant.client import (
                QdrantClient,
            )

            cls.BACKENDS.setdefault(BackendType.QDRANT, QdrantClient)

    @staticmethod
    def qdrant_enabled() -> bool:
        # Read settings directly so deployments without Qdrant never import
        # the provider package or the qdrant-client SDK.
        return bool(settings.QDRANT_URL) or (
            settings.MEMORY_READ_BACKEND == BackendType.QDRANT.value
        )

    @classmethod
    def _enabled_backends(cls) -> list[BackendType]:
        """Backends this deployment connects to.

        Elasticsearch and Neo4j are always required. Qdrant is opt-in and only
        created when ``QDRANT_URL`` is set or ``MEMORY_READ_BACKEND=QDRANT``,
        so existing deployments never open a Qdrant connection.
        """
        backends = [BackendType.ELASTIC, BackendType.NEO4J]
        if cls.qdrant_enabled():
            backends.append(BackendType.QDRANT)
        return backends

    async def initialize(self) -> None:
        self._ensure_builtin_backends_registered()
        # Fail fast on a misconfigured read backend before opening any connection.
        self._read_backend = self._resolve_read_backend()

        async with self._lock:
            missing = [
                kind
                for kind in self._enabled_backends()
                if kind not in self._clients
            ]
            if not missing:
                return

            created: dict[BackendType, BaseClient] = {}
            try:
                for backend_type in missing:
                    client_type = self.BACKENDS.get(backend_type)
                    if client_type is None:
                        raise RuntimeError(
                            f"Backend {backend_type.value} is not registered"
                        )
                    try:
                        created[backend_type] = await client_type.create()
                    except Exception as exc:
                        # Qdrant is only a mirror unless it serves reads.
                        if (
                            backend_type != BackendType.QDRANT
                            or self._read_backend == BackendType.QDRANT
                        ):
                            raise
                        logger.warning(
                            "Qdrant unavailable at startup, continuing without it: %s",
                            type(exc).__name__,
                        )
            except BaseException:
                if created:
                    await asyncio.gather(
                        *(client.close() for client in created.values()),
                        return_exceptions=True,
                    )
                raise

            self._clients.update(created)

    def get_client(self, backend_type: BackendType) -> BaseClient:
        try:
            return self._clients[backend_type]
        except KeyError:
            raise RuntimeError(
                "BackendFactory is not initialized; use "
                "`await BackendFactory.create()` first"
            ) from None

    def get_write_client(
        self,
        label: MemoryNodeLabel,
        dim: StorageBackendType,
    ) -> BaseClient:
        del label  # FEATURE: Reserved for future per-node overrides.
        if dim not in self._WRITE_DIMENSIONS:
            raise ValueError(f"Unsupported write storage dimension: {dim}")
        return self.get_client(BackendType.NEO4J)

    def get_read_client(
        self,
        label: MemoryNodeLabel,
        dim: StorageBackendType,
    ) -> BaseClient:
        if dim not in self._READ_DIMENSIONS:
            raise ValueError(f"Unsupported read storage dimension: {dim}")
        # RAG 记忆空间固定走 ES：它只存在于独立索引 rag_memory_current，不存在
        # Neo4j 节点。MEMORY_READ_BACKEND 只负责切换图侧（GRAPH/TEXT/VECTOR_MAIN_READ）
        # 的读取后端，不能影响 RAG 标签，否则 NEO4J 配置下 RAG 召回会查空。
        # 用 .value 与集合内容保持同一取值口径；同时兼容调用方直接传字符串
        label_value = getattr(label, "value", label)
        if str(label_value) in self.ELASTIC_ONLY_LABELS:
            return self.get_client(BackendType.ELASTIC)
        return self.get_client(self._read_backend)

    def get_node_clients(
        self,
        label: MemoryNodeLabel,
        dim: StorageBackendType,
    ) -> list[BaseClient]:
        del label  # FEATURE: Reserved for future per-node overrides.
        if dim not in self._FANOUT_DIMENSIONS:
            raise ValueError(f"Unsupported node storage dimension: {dim}")

        backend_types = self.FANOUTS.get(dim, [])
        return [self.get_client(backend_type) for backend_type in backend_types]

    def get_relationship_client(self) -> BaseClient:
        return self.get_client(BackendType.NEO4J)

    def get_graph_write_client(self) -> BaseClient:
        """Return the transactional graph writer client."""
        return self.get_client(BackendType.NEO4J)

    def get_authoritative_node_reader(
        self,
        label: MemoryNodeLabel,
    ) -> BaseClient:
        """Return the authoritative graph reader for node scanning.

        Always returns Neo4j, never the configured read backend: Elasticsearch
        is a projection of the graph and can lag behind it, so bulk rebuilds
        must page the write of record to avoid rebuilding from stale text.

        :param label: Reserved for future per-node overrides.
        :return: the Neo4j client as the authoritative source of truth.
        """
        del label  # FEATURE: Reserved for future per-node overrides.
        return self.get_client(BackendType.NEO4J)

    async def close(self) -> None:
        async with self._lock:
            clients = tuple(self._clients.values())
            self._clients.clear()

        if clients:
            await asyncio.gather(*(client.close() for client in clients))
