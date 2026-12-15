import uuid
from datetime import datetime
from typing import Self

from pydantic import BaseModel, Field, field_serializer, ConfigDict, computed_field

from app.core.memory.enums import Neo4jNodeType, StorageType
from app.core.memory.models.community_retrieval_models import CommunityRetrievalTrace
from app.core.memory.storage.enums import MemoryNodeLabel
from app.core.memory.retrieval_trace.models import (
    RetrievalExecutionTrace,
    RetrievalScoreTrace,
)
from app.schemas.memory_config_schema import MemoryConfig


class LongTermMemoryInput(BaseModel):
    """长期记忆工具输入参数"""
    question: str = Field(
        description="经过优化重写的查询问题。请将用户的原始问题重写为更合适的检索形式，包含关键词，上下文和具体描述，注意错词检查并且改写")
    search_mode: str = Field(
        default="express",
        description="检索模式（默认为 express）。"
                    "deep=深度检索：拆解复杂问题并做关系(图)检索，返回汇总答案，适合复杂/关系类问题；"
                    "normal=普通检索：拆解问题做混合检索，返回汇总答案，适合一般性问题；"
                    "quick=快速检索：单次混合检索直接返回原始数据(不拆解/不汇总)，需自行据此推断，适合简单查询或需要原始证据；"
                    "express=极速检索：单次关键词检索直接返回原始数据(不拆解/不汇总)，需自行据此推断，适合简单查询或需要原始证据；"
                    "meta=元数据检索：仅返回用户画像、偏好、习惯等元数据，不做图检索，适合'我的偏好是什么'、'我是什么职业'等用户档案类问题。"
    )


class MemoryContext(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    end_user_id: str
    app_id: uuid.UUID | None = None
    config_id: uuid.UUID | None = None
    memory_config: MemoryConfig | None = None
    storage_type: StorageType = StorageType.NEO4J
    user_rag_memory_id: str | None = None
    conversation_id: str | None = None
    draft: bool = Field(default=False)
    language: str = "zh"


class Memory(BaseModel):
    source: Neo4jNodeType | MemoryNodeLabel = Field(...)
    score: float = Field(default=0.0)
    content: str = Field(default="")
    data: dict = Field(default_factory=dict)
    query: str = Field(...)
    id: str = Field(...)
    retrieval_trace: RetrievalScoreTrace | None = Field(default=None, exclude=True)

    @field_serializer("source")
    def serialize_source(self, v) -> str:
        return v.value

    @field_serializer("score")
    def serialize_score(self, v: float) -> float:
        return round(v, 2)


class RelationMemory(BaseModel):
    source: str = ""
    relation: str = ""
    target: str = ""
    target_desc: str = ""
    target_id: str = ""

    @property
    def dedup_key(self) -> tuple:
        return self.source, self.relation, self.target


class QuestionSplit(BaseModel):
    questions: list = Field(default_factory=list)


class EntityPair(BaseModel):
    source_id: str = ""
    target_id: str = ""


class RelationSearchResult(BaseModel):
    pairs: list[EntityPair] = Field(default_factory=list)


class MemorySearchResult(BaseModel):
    memories: list[Memory]
    relations: list[RelationMemory] = Field(default_factory=list)
    content_str: str = Field(default="")
    community_trace: CommunityRetrievalTrace | None = Field(default=None, exclude=True)
    execution_trace: RetrievalExecutionTrace | None = Field(default=None, exclude=True)
    # QUICK 在全局截断前执行的同源去重摘要，仅供日志使用，不对外输出。
    dedup_summary: dict = Field(default_factory=dict, exclude=True)
    # 本次读取自己生成的 LLM 总结（仅调用成功且解析出非空文本时存在）。
    # 仅供读取展示卡片选择正文使用，不对外输出；__add__ 会新建结果对象，
    # 因此由流水线在合并之后赋值，不从 L0 或子查询继承。
    generated_summary: str | None = Field(default=None, exclude=True)

    @property
    def content(self) -> str:
        parts = []
        if self.content_str:
            parts.append(self.content_str)
        else:
            parts.append("\n".join([memory.content for memory in self.memories]))
            if self.relations:
                from app.core.memory.read_services.search_engine.result_builder import build_relation_content
                parts.append("\n".join([build_relation_content(rel) for rel in self.relations]))
        return "\n".join(parts)

    @computed_field
    @property
    def count(self) -> int:
        return len(self.memories)

    def filter(self, score_threshold: float) -> Self:
        self.memories = [memory for memory in self.memories if memory.score >= score_threshold]
        return self

    def _dedup_relations(self) -> None:
        seen = set()
        unique = []
        for rel in self.relations:
            key = rel.dedup_key
            if key not in seen:
                seen.add(key)
                unique.append(rel)
        self.relations = unique

    def __add__(self, other: "MemorySearchResult") -> "MemorySearchResult":
        if not isinstance(other, MemorySearchResult):
            raise TypeError(f"unsupported operand type({type(other)}) for +")

        merged = MemorySearchResult(memories=list(self.memories))

        ids = {m.id for m in merged.memories}

        for memory in other.memories:
            if memory.id not in ids:
                merged.memories.append(memory)
                ids.add(memory.id)

        merged.relations = list(self.relations)
        seen_rel_keys = {r.dedup_key for r in merged.relations}
        for rel in other.relations:
            key = rel.dedup_key
            if key not in seen_rel_keys:
                merged.relations.append(rel)
                seen_rel_keys.add(key)

        merged.content_str = other.content_str or self.content_str
        return merged


class ForgetLog(BaseModel):
    node_id: str = Field(...)
    end_user_id: uuid.UUID = Field(...)
    node_type: str = Field(...)
    content: str = Field(...)
    trigger: int = Field(...)
    reason: str = Field(...)
    recoverable: bool = Field(...)
    operator: uuid.UUID | None = Field(default=None)

    delete_at: datetime = Field(...)
    is_recovered: bool = Field(default=False)
