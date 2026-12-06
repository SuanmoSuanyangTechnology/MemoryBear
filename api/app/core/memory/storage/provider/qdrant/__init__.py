from app.core.memory.storage.enums import BackendType
from app.core.memory.storage.provider.factory import BackendFactory
from app.core.memory.storage.provider.qdrant.client import QdrantClient

BackendFactory.register(BackendType.QDRANT, QdrantClient)
