"""Summary-local error translation around the current shared model factories."""

from redbear_model.errors import RemoteInvokeError, RemoteInvokeProtocolError

from src.application.ports.shared.chat_model import ChatModel
from src.application.ports.shared.chat_model_factory import ChatModelFactory
from src.application.ports.shared.embedding_model import EmbeddingModel
from src.application.ports.shared.embedding_model_factory import EmbeddingModelFactory
from src.infrastructure.scene_summary_model_errors import ModelServiceProtocolError, to_host_error


class SummaryChatModel(ChatModel):
    def __init__(self, inner):
        self._inner = inner

    def invoke(self, input, **kwargs):
        try:
            return self._inner.invoke(input, **kwargs)
        except RemoteInvokeError as exc:
            raise to_host_error(exc) from exc

    def call_structured(self, input, schema, **kwargs):
        try:
            return self._inner.call_structured(input, schema, **kwargs)
        except RemoteInvokeError as exc:
            raise to_host_error(exc) from exc


class SummaryChatModelFactory(ChatModelFactory):
    def __init__(self, inner: ChatModelFactory):
        self._inner = inner

    def chat_model(self, config_id, tenant_id, *, timeout_seconds=None):
        return SummaryChatModel(
            self._inner.chat_model(config_id, tenant_id, timeout_seconds=timeout_seconds)
        )


class SummaryEmbeddingModel(EmbeddingModel):
    def __init__(self, inner: EmbeddingModel):
        self._inner = inner

    def embed_documents(self, texts):
        try:
            return self._inner.embed_documents(texts)
        except RemoteInvokeProtocolError as exc:
            # The API validates vector count after its transport translation.
            detail = str(exc).removeprefix("Remote invoke protocol error: ")
            if detail.startswith("embedding result shape mismatch:"):
                raise ModelServiceProtocolError(detail.replace("got no", "got -1")) from exc
            raise to_host_error(exc) from exc
        except RemoteInvokeError as exc:
            raise to_host_error(exc) from exc

    def embed_query(self, text):
        vectors = self.embed_documents([text])
        return vectors[0] if vectors and vectors[0] else []


class SummaryEmbeddingModelFactory(EmbeddingModelFactory):
    def __init__(self, inner: EmbeddingModelFactory):
        self._inner = inner

    def embedding_model(self, config_id, tenant_id, *, timeout_seconds=None):
        return SummaryEmbeddingModel(
            self._inner.embedding_model(config_id, tenant_id, timeout_seconds=timeout_seconds)
        )
