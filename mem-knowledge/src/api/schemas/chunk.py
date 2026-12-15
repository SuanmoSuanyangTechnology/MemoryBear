"""Chunk and retrieval request schemas copied from the legacy API."""

import uuid
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ...rag.models.chunk import QAChunk
from .knowledge_metadata import FilterGroup, MetadataFilterMode
from .rerank import RerankMode, RerankWeights

IMAGE_QUERY_TOP_N = 20


class RetrieveType(StrEnum):
    PARTICIPLE = "participle"
    SEMANTIC = "semantic"
    Graph = "graph"
    HYBRID = "hybrid"
    WIKI_FAQ = "wiki-faq"

    @classmethod
    def _missing_(cls, value: object) -> "RetrieveType | None":
        if isinstance(value, str):
            normalized = value.strip().lower()
            return next((kind for kind in cls if kind.value == normalized), None)
        return None

    @property
    def public_value(self) -> str:
        """类型发现接口保留历史标识，输入和内部处理统一使用小写。"""
        return "wiki-FAQ" if self is RetrieveType.WIKI_FAQ else self.value


class KnowledgeRetrievalSource(StrEnum):
    GENERAL = "general"
    EXTERNAL_API = "ex_api"
    MANAGER_API = "in_api"
    AGENT = "agent"
    WORKFLOW = "workflow"
    DRAFT = "draft"
    SANDBOX = "sandbox"
    SHARED_CHAT = "shared_chat"


class KnowledgeBaseConfig(BaseModel):
    kb_id: uuid.UUID
    similarity_threshold: float = Field(default=0.2, ge=0, le=1)
    vector_similarity_weight: float | None = Field(default=0.3, ge=0, le=1)
    rerank_score_threshold: float | None = Field(default=None, ge=0, le=1)
    top_k: int = Field(default=4, ge=1, le=100)
    retrieve_type: RetrieveType = RetrieveType.PARTICIPLE
    enable_graph_retrieval: int | None = Field(default=None, ge=0, le=1)
    rerank_mode: RerankMode | None = None
    rerank_weights: RerankWeights | None = None


class RetrievalPolicyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kb_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)
    rerank_id: uuid.UUID | None = None

    @field_validator("kb_ids")
    @classmethod
    def deduplicate_kb_ids(cls, value: list[uuid.UUID]) -> list[uuid.UUID]:
        return list(dict.fromkeys(value))


class RetrievalPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    participle: tuple[Literal["text", "image"], ...] = ("text",)
    semantic: tuple[Literal["text", "image"], ...] = ("text",)
    hybrid: tuple[Literal["text", "image"], ...] = ("text",)
    graph: tuple[Literal["text", "image"], ...] = ("text",)
    wiki_faq: tuple[Literal["text"], ...] = Field(default=("text",), alias="wiki-FAQ")


class TextRetrievalQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    modality: Literal["text"]
    content: str

    @field_validator("content")
    @classmethod
    def validate_content(cls, value: str) -> str:
        content = value.strip()
        if not content:
            raise ValueError("text query content must not be empty")
        return content


class ImageRetrievalQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    modality: Literal["image"]
    content: str = Field(min_length=1, repr=False)


type StructuredRetrievalQuery = Annotated[
    TextRetrievalQuery | ImageRetrievalQuery,
    Field(discriminator="modality"),
]
type RetrievalQuery = str | StructuredRetrievalQuery


def normalize_retrieval_query(
    query: RetrievalQuery,
) -> TextRetrievalQuery | ImageRetrievalQuery:
    if isinstance(query, str):
        return TextRetrievalQuery(modality="text", content=query)
    return query


class ChunkType(StrEnum):
    CHUNK = "chunk"
    PARENT = "parent"
    CHILD = "child"
    QA = "qa"


class ChunkCreate(BaseModel):
    content: str | QAChunk
    chunk_type: ChunkType = ChunkType.CHUNK
    parent_id: str | None = None

    @property
    def chunk_content(self) -> str:
        if isinstance(self.content, QAChunk):
            return self.content.question
        return self.content

    @property
    def is_qa(self) -> bool:
        return isinstance(self.content, QAChunk) or self.chunk_type == ChunkType.QA

    @property
    def qa_metadata(self) -> dict:
        if isinstance(self.content, QAChunk):
            return {
                "chunk_type": "qa",
                "question": self.content.question,
                "answer": self.content.answer,
            }
        if self.chunk_type == ChunkType.QA:
            return {"chunk_type": "qa", "question": self.content, "answer": ""}
        return {}

    @property
    def type_metadata(self) -> dict:
        metadata = {"chunk_type": self.chunk_type.value}
        if self.chunk_type == ChunkType.CHILD and self.parent_id:
            metadata["parent_id"] = self.parent_id
        return metadata


class ChunkUpdate(BaseModel):
    content: str | QAChunk

    @property
    def chunk_content(self) -> str:
        if isinstance(self.content, QAChunk):
            return self.content.question
        return self.content

    @property
    def is_qa(self) -> bool:
        return isinstance(self.content, QAChunk)

    @property
    def qa_metadata(self) -> dict:
        if isinstance(self.content, QAChunk):
            return {
                "chunk_type": "qa",
                "question": self.content.question,
                "answer": self.content.answer,
            }
        return {}


class _ChunkRetrieveBase(BaseModel):
    model_config = ConfigDict(extra="ignore")

    query: RetrievalQuery
    kb_ids: list[uuid.UUID] = Field(default_factory=list)
    ex_ids: list[str] | None = None
    file_names_filter: list[str] | None = None
    similarity_threshold: float | None = Field(None, ge=0, le=1)
    vector_similarity_weight: float | None = Field(None, ge=0, le=1)
    top_k: int = Field(20, ge=1, le=100)
    retrieve_type: RetrieveType | None = Field(
        None,
        description="检索方式，忽略大小写及首尾空格；FAQ 使用 wiki-faq，兼容历史 wiki-FAQ。",
    )
    enable_graph_retrieval: int = Field(0, ge=0, le=1)
    rerank_score_threshold: float | None = Field(None, ge=0, le=1)
    rerank_mode: RerankMode | None = None
    rerank_weights: RerankWeights | None = None
    metadata_filters: list[FilterGroup] | None = None
    metadata_filter_mode: MetadataFilterMode = MetadataFilterMode.MANUAL

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: RetrievalQuery) -> RetrievalQuery:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("query must not be empty")
            return stripped
        return value

    @property
    def normalized_query(self) -> TextRetrievalQuery | ImageRetrievalQuery:
        return normalize_retrieval_query(self.query)


class HttpChunkRetrieve(_ChunkRetrieveBase):
    """管理端与 V1 HTTP 公开检索只接收已发布字段。"""

    @model_validator(mode="after")
    def validate_knowledge_ids(self) -> "HttpChunkRetrieve":
        if not self.kb_ids and not self.ex_ids:
            raise ValueError("kb_ids and ex_ids cannot both be empty")
        return self


class ChunkRetrieve(_ChunkRetrieveBase):
    knowledge_bases: list[KnowledgeBaseConfig] = Field(default_factory=list)
    top_n: int | None = Field(20, ge=1, le=100)
    rerank_id: uuid.UUID | None = None
    metadata_filters_resolved: bool = False

    @model_validator(mode="after")
    def resolve_top_n(self) -> "ChunkRetrieve":
        if not self.kb_ids and not self.ex_ids and not self.knowledge_bases:
            raise ValueError("kb_ids, ex_ids and knowledge_bases cannot all be empty")
        top_k = self.top_k or 20
        if isinstance(self.normalized_query, ImageRetrievalQuery):
            self.top_n = IMAGE_QUERY_TOP_N
        elif self.top_n is None or "top_n" not in self.model_fields_set:
            self.top_n = max(top_k, 20)
        elif self.top_n < top_k:
            raise ValueError("top_n must be greater than or equal to top_k")
        return self


class ChunkBatchCreate(BaseModel):
    items: list[ChunkCreate] = Field(..., min_length=1)


ChunkIndexStatus = Literal["pending", "indexing", "done", "failed", "not_required"]


class ChunkView(BaseModel):
    chunk_id: str
    knowledge_id: uuid.UUID
    document_id: uuid.UUID
    content: str
    sort_id: int
    status: int
    is_enabled: bool
    chunk_type: str | None
    block_type: str | None
    parent_id: str | None
    source_chunk_id: str | None
    question: str | None
    answer: str | None
    asset_file_ids: list[str]
    vision_text: str | None
    heading: str | None
    index_status: ChunkIndexStatus
    page_content: str
    vector: list[float] | None = None
    metadata: dict
    children: list["ChunkView"] | None = None


class ChunkPageInfo(BaseModel):
    page: int
    pagesize: int
    total: int
    has_next: bool


class ChunkPage(BaseModel):
    items: list[ChunkView]
    page: ChunkPageInfo


class ChunkDeleteResult(BaseModel):
    chunk_id: str
    index_status: ChunkIndexStatus
