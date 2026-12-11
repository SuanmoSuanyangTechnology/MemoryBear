"""Graph models for Neo4j knowledge graph nodes and edges.

This module contains Pydantic models representing nodes and edges
in the Neo4j knowledge graph, including dialogues, statements,
chunks, entities, and their relationships.

Classes:
    Edge: Base class for all graph edges
    ChunkEdge: Edge connecting chunks
    ChunkEntityEdge: Edge connecting chunks to entities
    ChunkDialogEdge: Edge connecting chunks to dialogues
    StatementChunkEdge: Edge connecting statements to chunks
    StatementEntityEdge: Edge connecting statements to entities
    EntityEntityEdge: Edge connecting related entities
    Node: Base class for all graph nodes
    DialogueNode: Node representing a dialogue
    StatementNode: Node representing a statement
    ChunkNode: Node representing a conversation chunk
    ExtractedEntityNode: Node representing an extracted entity
    MemorySummaryNode: Node representing a memory summary
    PreferenceNode: Node representing a domain-scoped preference bucket
"""

import re
from datetime import datetime, timezone
from typing import List, Literal, Optional
from uuid import uuid4

from app.core.memory.emotion.emotion_buckets import normalize_emotion_type
from app.core.memory.utils.alias_utils import validate_aliases
from app.core.memory.utils.data.ontology import TemporalInfo
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def parse_historical_datetime(v):
    """支持任意年份的日期解析，包括历史日期（如公元755年）
    
    Python datetime 支持公元1年到9999年的日期
    此函数手动解析 ISO 8601 格式的日期字符串，支持1-4位年份
    
    Args:
        v: 日期值（可以是 None、datetime 对象、Neo4j DateTime 对象或字符串）
        
    Returns:
        datetime 对象或 None
    """
    if v is None:
        return v

    # 处理 Neo4j DateTime 对象
    if hasattr(v, 'to_native'):
        return v.to_native()

    # 处理 Python datetime 对象
    if isinstance(v, datetime):
        return v

    if isinstance(v, str):
        # 匹配 ISO 8601 格式：YYYY-MM-DD 或 YYYY-MM-DDTHH:MM:SS[.ffffff][Z|±HH:MM]
        # 支持1-4位年份
        pattern = r'^(\d{1,4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(?:Z|([+-]\d{2}:\d{2}))?)?'
        match = re.match(pattern, v)

        if match:
            try:
                year = int(match.group(1))
                month = int(match.group(2))
                day = int(match.group(3))
                hour = int(match.group(4)) if match.group(4) else 0
                minute = int(match.group(5)) if match.group(5) else 0
                second = int(match.group(6)) if match.group(6) else 0
                microsecond = 0

                # 处理微秒
                if match.group(7):
                    # 补齐或截断到6位
                    us_str = match.group(7).ljust(6, '0')[:6]
                    microsecond = int(us_str)

                # 处理时区
                tzinfo = None
                if 'Z' in v or match.group(8):
                    tzinfo = timezone.utc

                # 创建 datetime 对象
                return datetime(year, month, day, hour, minute, second, microsecond, tzinfo=tzinfo)

            except (ValueError, OverflowError):
                # 日期值无效（如月份13、日期32等）
                return None

        # 如果不匹配模式，尝试使用 fromisoformat（用于标准格式）
        try:
            return datetime.fromisoformat(v.replace('Z', '+00:00'))
        except Exception:
            return None

    return v


class Edge(BaseModel):
    """Base class for all graph edges in the knowledge graph.

    Attributes:
        id: Unique identifier for the edge
        source: ID of the source node
        target: ID of the target node
        end_user_id: End user ID for multi-tenancy
        run_id: Unique identifier for the pipeline run that created this edge
        created_at: Timestamp when the edge was created (system perspective)
    """
    id: str = Field(default_factory=lambda: uuid4().hex, description="A unique identifier for the edge.")
    source: str = Field(..., description="The ID of the source node.")
    target: str = Field(..., description="The ID of the target node.")
    end_user_id: str = Field(..., description="The end user ID of the edge.")
    run_id: str = Field(default_factory=lambda: uuid4().hex, description="Unique identifier for this pipeline run.")
    created_at: datetime = Field(..., description="The valid time of the edge from system perspective.")


class ChunkEdge(Edge):
    """Edge connecting two chunks in sequence."""
    pass


class ChunkEntityEdge(Edge):
    """Edge connecting a chunk to an entity mentioned in it."""
    pass


class ChunkDialogEdge(Edge):
    """Edge connecting a chunk to its parent dialog.

    Attributes:
        sequence_number: Order of this chunk within the dialog
    """
    sequence_number: int = Field(..., description="Order of this chunk within the dialog")


class StatementChunkEdge(Edge):
    """Edge connecting a statement to its parent chunk."""
    pass


class StatementEntityEdge(Edge):
    """Edge connecting a statement to entities extracted from it.

    Attributes:
        connect_strength: Classification of connection strength ('Strong' or 'Weak')
    """
    connect_strength: str = Field(..., description="Strong VS Weak about this statement-entity edge")


class EntityEntityEdge(Edge):
    """Edge connecting related entities (from triplet relationships).

    Attributes:
        relation_type: Type of relationship as defined in ontology
        relation_value: Optional value of the relation
        statement: The statement text where this relationship was found
        source_statement_id: ID of the statement where this relationship was extracted
        valid_at: Optional start date of temporal validity
        invalid_at: Optional end date of temporal validity
    """
    relation_type: str = Field(..., description="Relation type as defined in ontology")
    relation_type_id: Optional[int] = Field(default=None, description="Ontology ID for predicate (1-13). None indicates unknown/unmapped predicate.")
    relation_type_surface: str = Field(..., description="Source-text relation phrase expressing this predicate")
    relation_type_description: str = Field(default="", description="Chinese definition of the relation type from ontology")
    relation_value: Optional[str] = Field(None, description="Value of the relation")
    statement: str = Field(..., description='The statement of the edge.')
    source_statement_id: str = Field(..., description="Statement where this relationship was extracted")
    valid_at: Optional[datetime] = Field(None, description="Temporal validity start")
    invalid_at: Optional[datetime] = Field(None, description="Temporal validity end")

    @field_validator('valid_at', 'invalid_at', mode='before')
    @classmethod
    def validate_datetime(cls, v):
        """使用通用的历史日期解析函数"""
        return parse_historical_datetime(v)


class PerceptualEdge(Edge):
    """
    Edge connecting ExtractedEntity to PerceptualNode (HAS_PERCEPTUAL).
    Edge connecting Chunk to PerceptualNode (HAS_PERCEPTUAL).
    语义：一个 Entity 关联到一个语义相似度 ≥ 阈值（或作为兜底选中的最高相似度）的感知记忆。
         一个 Chunk 关联到一个感知记忆（多模态文件）。

    Attributes:
        perceptual_type: 感知记忆模态类型 (image/video/audio/document)
        perceptual_type_id: 模态类型数字枚举 (101=image, 102=video, 103=audio, 104=document)
        source_type: 源节点类型判别符，用于写库时选择对应 Cypher
                     - "chunk"  : source 为 Chunk.id
                     - "entity" : source 为 ExtractedEntity.id（默认）
    """
    perceptual_type: str = Field(..., description="感知记忆模态类型: image/video/audio/document")
    perceptual_type_id: int = Field(..., description="模态类型数字枚举: 101=image, 102=video, 103=audio, 104=document")
    source_type: str = Field(
        default="entity",
        description="源节点类型判别符：'chunk' 表示 Chunk→Perceptual，'entity' 表示 ExtractedEntity→Perceptual",
    )


class Node(BaseModel):
    """Base class for all graph nodes in the knowledge graph.

    Attributes:
        id: Unique identifier for the node
        name: Name of the node
        end_user_id: End user ID for multi-tenancy
        run_id: Unique identifier for the pipeline run that created this node
        created_at: Timestamp when the node was created (system perspective)
    """
    id: str = Field(..., description="The unique identifier for the node.")
    name: str = Field(..., description="The name of the node.")
    end_user_id: str = Field(..., description="The end user ID of the node.")
    run_id: str = Field(default_factory=lambda: uuid4().hex, description="Unique identifier for this pipeline run.")
    created_at: datetime = Field(..., description="The valid time of the node from system perspective.")


class DialogueNode(Node):
    """Node representing a dialogue in the knowledge graph.

    Attributes:
        ref_id: Reference identifier linking to external dialog system
        content: Full dialogue content as text
        dialog_embedding: Optional embedding vector for the entire dialogue
        config_id: Configuration ID used to process this dialogue
        write_mode: Write pipeline marker ('fast' | 'normal')
        emotion: BERT top_emotion label written by Fast Write; None when the emotion service fails/times out or is unconfigured
        emotion_score: BERT top_score (sigmoid probability, 0.0-1.0) paired with `emotion`; None under the same degraded conditions
    """
    ref_id: str = Field(..., description="Reference identifier of the dialog")
    content: str = Field(..., description="Dialogue content")
    dialog_embedding: Optional[List[float]] = Field(None, description="Dialog embedding vector")
    config_id: Optional[int | str] = Field(None,
                                           description="Configuration ID used to process this dialogue (integer or string)")
    
    write_mode: str = Field(default="normal",description="写入管线标识：'fast' | 'normal'")
    emotion: Optional[str] = Field(default=None,description="BERT top_emotion；服务失败时为 None")
    emotion_score: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="BERT top_score（sigmoid 概率）；服务失败时为 None",
    )


class SceneSummaryNode(BaseModel):
    """A stable, idempotent long-term summary of one Scene."""

    id: str
    end_user_id: str
    conversation_id: str | None = None
    content: str
    topic_scope: str | None = None
    summary_embedding: List[float]
    source_message_ids: List[str]
    start_message_id: str
    end_message_id: str
    started_at: datetime
    ended_at: datetime
    turn_count: int
    close_reason: str
    config_id: str | None = None
    community_eligibility: Literal["ELIGIBLE", "NOT_ELIGIBLE"]
    community_category_l1: str | None = None
    scene_community_id: str | None = None
    community_status: Literal["INACTIVE", "ACTIVE"] | None = None
    created_at: datetime
    updated_at: datetime


class SceneCommunityNode(BaseModel):
    """A bounded community of SceneSummary nodes for one end user."""

    id: str = Field(min_length=1)
    end_user_id: str = Field(min_length=1)
    category_l1: str = Field(min_length=1)
    topic_name: str | None = None
    topic_scope: str | None = None
    boundary_instance_anchor: str | None = None
    boundary_lifecycle_anchor: str | None = None
    boundary_primary_matter: str | None = None
    boundary_include_rule: str | None = None
    boundary_exclude_rule: str | None = None
    summary: str = Field(min_length=1)
    summary_embedding: List[float] = Field(min_length=1)
    member_count: int = Field(ge=1)
    started_at: datetime
    ended_at: datetime
    created_at: datetime
    updated_at: datetime


class StatementNode(Node):
    """Node representing a statement extracted from dialogue.

    Attributes:
        chunk_id: ID of the parent chunk this statement belongs to
        stmt_type: Type of the statement (from ontology)
        statement: The actual statement text content
        speaker: Optional speaker identifier ('用户' for user messages, 'AI' for AI responses)
        emotion_intensity: Optional emotion intensity (0.0-1.0) - displayed on node
        emotion_target: Optional emotion target (person or object name)
        emotion_subject: Optional emotion subject (self/other/object)
        emotion_type: Optional emotion type (10 buckets: neutral/joy/relief/anxiety/sadness/anger/
            frustration/loneliness/confusion/hope; legacy fear/surprise normalized on read)
        emotion_keywords: Optional list of emotion keywords (max 3)
        temporal_info: Temporal information extracted from the statement
        valid_at: Optional start date of temporal validity
        invalid_at: Optional end date of temporal validity
        statement_embedding: Optional embedding vector for the statement
        chunk_embedding: Optional embedding vector for the parent chunk
        connect_strength: Classification of connection strength ('Strong' or 'Weak')
        config_id: Configuration ID used to process this statement
        
        # ACT-R Memory Activation Properties
        importance_score: Importance score for memory activation (0.0-1.0), default 0.5
        activation_value: Current activation value calculated by ACT-R engine (0.0-1.0)
        access_history: List of ISO timestamp strings recording each access
        last_access_time: ISO timestamp of the most recent access
        access_count: Total number of times this node has been accessed
    """
    # Core fields (ordered as requested)
    chunk_id: str = Field(..., description="ID of the parent chunk")
    stmt_type: str = Field(..., description="Type of the statement")
    statement: str = Field(..., description="The statement text content")

    # Speaker identification
    speaker: Optional[str] = Field(
        None,
        description="Speaker identifier: 'user' for user messages, 'assistant' for AI responses"
    )

    # Emotion fields (ordered as requested, emotion_intensity first for display)
    emotion_intensity: Optional[float] = Field(
        None,
        ge=0.0,
        le=1.0,
        description="Emotion intensity: 0.0-1.0 (displayed on node)"
    )
    emotion_target: Optional[str] = Field(
        None,
        description="Emotion target: person or object name"
    )
    emotion_subject: Optional[str] = Field(
        None,
        description="Emotion subject: self/other/object"
    )
    emotion_type: Optional[str] = Field(
        None,
        description=(
            "Emotion type: neutral/joy/relief/anxiety/sadness/anger/frustration/loneliness/confusion/hope"
        )
    )
    emotion_keywords: Optional[List[str]] = Field(
        default_factory=list,
        description="Emotion keywords list, max 3 items"
    )

    # Temporal fields
    temporal_info: TemporalInfo = Field(..., description="Temporal information")
    valid_at: Optional[datetime] = Field(None, description="Temporal validity start")
    invalid_at: Optional[datetime] = Field(None, description="Temporal validity end")
    dialog_at: Optional[datetime] = Field(None, description="Absolute timestamp of the conversation this statement belongs to")

    # Reference resolution
    has_unsolved_reference: bool = Field(
        False,
        description="Whether the statement has unresolved references (used by reflection engine layer 2)"
    )
    is_permanent: bool = Field(
        False,
        description="Final permanent-memory state",
    )

    # Embedding and other fields
    statement_embedding: Optional[List[float]] = Field(None, description="Statement embedding vector")
    chunk_embedding: Optional[List[float]] = Field(None, description="Chunk embedding vector")
    connect_strength: str = Field(..., description="Strong VS Weak classification of this statement")
    config_id: Optional[int | str] = Field(None,
                                           description="Configuration ID used to process this statement (integer or string)")

    # ACT-R Memory Activation Properties
    importance_score: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Importance score for memory activation (0.0-1.0), default 0.5"
    )
    activation_value: Optional[float] = Field(
        None,
        ge=0.0,
        le=1.0,
        description="Current activation value calculated by ACT-R engine (0.0-1.0)"
    )
    access_history: List[str] = Field(
        default_factory=list,
        description="List of ISO timestamp strings recording each access"
    )
    last_access_time: Optional[str] = Field(
        None,
        description="ISO timestamp of the most recent access"
    )
    access_count: int = Field(
        default=0,
        ge=0,
        description="Total number of times this node has been accessed"
    )

    @field_validator('valid_at', 'invalid_at', 'dialog_at', mode='before')
    @classmethod
    def validate_datetime(cls, v):
        """使用通用的历史日期解析函数"""
        return parse_historical_datetime(v)

    @field_validator('emotion_type', mode='before')
    @classmethod
    def validate_emotion_type(cls, v):
        """Normalize emotion type to the 10 buckets (legacy fear/surprise mapped; unknown → None, never raises)"""
        return normalize_emotion_type(v)

    @field_validator('emotion_subject', mode='before')
    @classmethod
    def validate_emotion_subject(cls, v):
        """Validate emotion subject is one of the valid values"""
        if v is None:
            return v
        valid_subjects = ['self', 'other', 'object']
        if v not in valid_subjects:
            raise ValueError(f"emotion_subject must be one of {valid_subjects}, got {v}")
        return v

    @field_validator('emotion_keywords', mode='before')
    @classmethod
    def validate_emotion_keywords(cls, v):
        """Validate emotion keywords list has max 3 items"""
        if v is None:
            return []
        if not isinstance(v, list):
            return []
        # Limit to max 3 keywords
        return v[:3]


class ChunkNode(Node):
    """Node representing a chunk of conversation in the knowledge graph.

    Attributes:
        dialog_id: ID of the parent dialog
        content: The text content of the chunk
        speaker: Speaker identifier ('user' or 'assistant')
        chunk_embedding: Optional embedding vector for the chunk
        sequence_number: Order of this chunk within the dialog
        metadata: Additional chunk metadata as key-value pairs
    """
    dialog_id: str = Field(..., description="ID of the parent dialog")
    content: str = Field(..., description="The text content of the chunk")
    speaker: Optional[str] = Field(None, description="Speaker identifier: 'user' for user messages, 'assistant' for AI responses")
    chunk_embedding: Optional[List[float]] = Field(None, description="Chunk embedding vector")
    sequence_number: int = Field(..., description="Order of this chunk within the dialog")
    metadata: dict = Field(default_factory=dict, description="Additional chunk metadata")


class ExtractedEntityNode(Node):
    """Node representing an extracted entity in the knowledge graph.
    
    This class represents entities extracted from dialogue statements. Each entity
    has a primary name and can have multiple aliases (alternative names). The aliases
    feature enables better entity deduplication and disambiguation by tracking all
    known names for an entity.

    Attributes:
        entity_idx: Unique numeric identifier for the entity
        statement_id: ID of the statement this entity was extracted from
        entity_type: Type/category of the entity (e.g., PERSON, ORGANIZATION, LOCATION)
        description: Textual description of the entity
        aliases: List of alternative names for the entity. This field:
                 - Stores all known alternative names in the SAME LANGUAGE as the entity name
                 - Automatically filters out invalid values (None, empty strings)
                 - Removes duplicates (case-insensitive) and names matching the primary name
                 - Is used in fuzzy matching to improve entity deduplication
                 - Is populated during triplet extraction and entity merging processes
                 - Has a recommended maximum of 50 aliases per entity
                 - CRITICAL: Aliases must be in the same language as the entity name (no translation)
        name_embedding: Optional embedding vector for the entity name
        fact_summary: Summary of facts about this entity
        connect_strength: Classification of connection strength ('Strong', 'Weak', or 'Both')
        config_id: Configuration ID used to process this entity (integer or string)
        
        # ACT-R Memory Activation Properties
        importance_score: Importance score for memory activation (0.0-1.0), default 0.5
        activation_value: Current activation value calculated by ACT-R engine (0.0-1.0)
        access_history: List of ISO timestamp strings recording each access
        last_access_time: ISO timestamp of the most recent access
        access_count: Total number of times this node has been accessed
    """
    entity_idx: int = Field(..., description="Unique identifier for the entity")
    statement_id: str = Field(..., description="Statement this entity was extracted from")
    entity_type: str = Field(..., description="Type of the entity")
    type_id: Optional[int] = Field(default=None, description="Ontology ID for entity type (1-13). None indicates unknown/unmapped type.")
    type_description: str = Field(default="", description="Chinese definition of the entity type from ontology")
    description: str = Field(..., description="Entity description")
    example: str = Field(
        default="",
        description="A concise example (around 20 characters) to help understand the entity"
    )
    aliases: List[str] = Field(
        default_factory=list,
        description="Entity aliases - alternative names for this entity"
    )
    name_embedding: Optional[List[float]] = Field(default_factory=list, description="Name embedding vector")
    # TODO: fact_summary 功能暂时禁用，待后续开发完善后启用
    # fact_summary: str = Field(default="", description="Summary of the fact about this entity")
    connect_strength: str = Field(..., description="Strong VS Weak about this entity")
    config_id: Optional[int | str] = Field(None,
                                           description="Configuration ID used to process this entity (integer or string)")

    # ACT-R Memory Activation Properties
    importance_score: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Importance score for memory activation (0.0-1.0), default 0.5"
    )
    activation_value: Optional[float] = Field(
        None,
        ge=0.0,
        le=1.0,
        description="Current activation value calculated by ACT-R engine (0.0-1.0)"
    )
    access_history: List[str] = Field(
        default_factory=list,
        description="List of ISO timestamp strings recording each access"
    )
    last_access_time: Optional[str] = Field(
        None,
        description="ISO timestamp of the most recent access"
    )
    access_count: int = Field(
        default=0,
        ge=0,
        description="Total number of times this node has been accessed"
    )

    # Explicit Memory Classification
    is_explicit_memory: bool = Field(
        default=False,
        description="Whether this entity represents explicit/semantic memory (knowledge, concepts, definitions, theories, principles)"
    )

    # 旧用户 metadata 字段（待废弃）：停止新增提取，合并时保留历史值，迁移后统一删除
    core_facts: List[str] = Field(default_factory=list, description="Stable basic facts about the user")
    traits: List[str] = Field(default_factory=list, description="Stable personality traits or behavioral tendencies")
    relations: List[str] = Field(default_factory=list, description="Durable relationships with people/groups/entities")
    goals: List[str] = Field(default_factory=list, description="Long-term goals or ongoing pursuits")
    interests: List[str] = Field(default_factory=list, description="Stable interests, preferences, or hobbies")
    beliefs_or_stances: List[str] = Field(default_factory=list, description="Stable beliefs, values, or stances")
    anchors: List[str] = Field(default_factory=list, description="Personally meaningful objects or symbols")
    events: List[str] = Field(default_factory=list, description="Durable personal experiences or milestones")
    extraction_count: int = Field(default=1, description="Number of times this entity was extracted")

    @field_validator('aliases', mode='before')
    @classmethod
    def validate_aliases_field(cls, v):  # 字段验证器 自动清理和验证 aliases 字段
        """Validate and clean aliases field using utility function.
        
        This validator ensures that the aliases field is always a valid list of strings.
        It filters out:
        - None values
        - Empty strings
        - Non-string types (after converting to string)
        - Duplicate values
        
        Args:
            v: The raw aliases value (can be None, list, or other types)
            
        Returns:
            A cleaned list of unique string aliases
            
        Example:
            >>> # Input: [None, "", "alias1", "alias1", 123]
            >>> # Output: ["alias1", "123"]
        """
        return validate_aliases(v)


class MemorySummaryNode(Node):
    """Node representing a memory summary with vector embedding.

    Attributes:
        summary_id: Unique identifier for the summary
        dialog_id: ID of the parent dialog
        chunk_ids: List of chunk IDs used to generate this summary
        content: Summary text content
        name: Title/name of the memory summary (generated by LLM, used as title in API)
        memory_type: Type/category of the episodic memory (e.g., Conversation, Project/Work, Learning, Decision, Important Event)
        summary_embedding: Optional embedding vector for the summary
        metadata: Additional metadata for the summary
        config_id: Configuration ID used to process this summary
        original_statement_id: ID of the original statement that was merged (for ACT-R forgetting)
        original_entity_id: ID of the original entity that was merged (for ACT-R forgetting)
        merged_at: Timestamp when the nodes were merged
        
        # ACT-R Memory Activation Properties
        importance_score: Importance score for memory activation (0.0-1.0), inherited from merged nodes
        activation_value: Current activation value calculated by ACT-R engine (0.0-1.0), inherited from merged nodes
        access_history: List of ISO timestamp strings recording each access (reset on creation)
        last_access_time: ISO timestamp of the most recent access (set to creation time)
        access_count: Total number of times this node has been accessed (reset to 1 on creation)
    """
    summary_id: str = Field(default_factory=lambda: uuid4().hex, description="Unique identifier for the summary")
    dialog_id: str = Field(..., description="ID of the parent dialog")
    chunk_ids: List[str] = Field(default_factory=list, description="List of chunk IDs used in the summary")
    content: str = Field(..., description="Summary text content")
    memory_type: Optional[str] = Field(None, description="Type/category of the episodic memory")
    summary_embedding: Optional[List[float]] = Field(None, description="Embedding vector for the summary")
    metadata: dict = Field(default_factory=dict, description="Additional metadata for the summary")
    config_id: Optional[int | str] = Field(None,
                                           description="Configuration ID used to process this summary (integer or string)")

    # ACT-R Forgetting Engine Properties
    original_statement_id: Optional[str] = Field(
        None,
        description="ID of the original statement that was merged (for traceability)"
    )
    original_entity_id: Optional[str] = Field(
        None,
        description="ID of the original entity that was merged (for traceability)"
    )
    merged_at: Optional[datetime] = Field(
        None,
        description="Timestamp when the nodes were merged"
    )

    # ACT-R Memory Activation Properties
    importance_score: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Importance score for memory activation (0.0-1.0), inherited from merged nodes"
    )
    activation_value: Optional[float] = Field(
        None,
        ge=0.0,
        le=1.0,
        description="Current activation value calculated by ACT-R engine (0.0-1.0), inherited from merged nodes"
    )
    access_history: List[str] = Field(
        default_factory=list,
        description="List of ISO timestamp strings recording each access (reset on creation)"
    )
    last_access_time: Optional[str] = Field(
        None,
        description="ISO timestamp of the most recent access (set to creation time)"
    )
    access_count: int = Field(
        default=1,
        ge=0,
        description="Total number of times this node has been accessed (reset to 1 on creation)"
    )


class PerceptualNode(Node):
    """Node representing a multimodal message in the knowledge graph.
    """
    perceptual_type: int
    file_path: str
    file_name: str
    file_ext: str
    summary: str
    keywords: list[str]
    topic: str
    domain: str
    file_type: str
    summary_embedding: list[float] | None


class AssistantOriginalNode(Node):
    """Node storing the original text of an Assistant message before pruning.

    Attributes:
        pair_id: Shared ID with the corresponding AssistantPrunedNode for pairing
        dialog_id: ID of the parent dialogue this message belongs to
        text: The full original Assistant response text
    """
    pair_id: str = Field(..., description="Shared pairing ID with the corresponding pruned node")
    dialog_id: str = Field(..., description="ID of the parent dialogue")
    text: str = Field(..., description="Original Assistant message text")


class AssistantPrunedNode(Node):
    """Node storing the pruned (compressed) text of an Assistant message.

    Attributes:
        pair_id: Shared ID with the corresponding AssistantOriginalNode for pairing
        dialog_id: ID of the parent dialogue this message belongs to
        text: The pruned memory hint text (or "NULL" if no memory value)
        memory_type: Type of the memory hint (comfort|suggestion|recommendation|warning|instruction|NULL)
        text_embedding: Optional embedding vector for semantic search on pruned text
    """
    pair_id: str = Field(..., description="Shared pairing ID with the corresponding original node")
    dialog_id: str = Field(..., description="ID of the parent dialogue")
    text: str = Field(..., description="Pruned assistant memory hint text")
    memory_type: str = Field(..., description="Memory type: comfort|suggestion|recommendation|warning|instruction|NULL")
    text_embedding: Optional[List[float]] = Field(None, description="Embedding vector for semantic search")


class AssistantPrunedEdge(Edge):
    """Edge connecting an AssistantOriginal node to its AssistantPruned node (PRUNED_TO).

    Attributes:
        pair_id: Shared pairing ID for traceability
    """
    pair_id: str = Field(..., description="Shared pairing ID for traceability")


class AssistantDialogEdge(Edge):
    """Edge connecting an AssistantOriginal node to its parent Dialogue node (BELONGS_TO_DIALOG)."""
    pass


class ConversationNode(Node):
    """Hub node representing a conversation session.

    Used to cluster all AssistantOriginal / AssistantPruned nodes that belong to
    the same conversation into a single connected component in the graph.
    The node id equals the conversation_id, so it is stable and reused
    (via MERGE) across multiple sliding-window write tasks.

    All write paths (Agent / Workflow / API Service) use real conversation_id,
    so the source distinction is no longer needed.

    Attributes:
        conversation_id: The conversation/session ID (equals node id)
    """
    conversation_id: str = Field(..., description="The conversation/session ID (equals node id)")


class AssistantConversationEdge(Edge):
    """Edge connecting an AssistantOriginal node to its Conversation hub node (BELONGS_TO_CONVERSATION)."""
    pass

class UserSourceNode(Node):
    """存储 user 消息被剪枝/规整前的完整原文，类似 dialog 节点。

    当 user 消息被语义剪枝后，生成 UserSource 节点保存该条 user 消息的
    完整原文（即剪枝/规整前的 memory_messages.content），为检索侧提供
    "Entity → 原文" 的回溯路径。

    name 属性值来自 LLM 产出的 processed_user_topic_entity_hint（实体锚点）。

    Attributes:
        message_seq: The message sequence number in memory_messages table
        original_text: Full original user message text before pruning
        pruned_text: The pruned/regularized text after processing (processed_user_msg)
        text_embedding: Embedding vector of original_text for semantic retrieval
    """
    message_seq: int = Field(..., description="Message sequence number in memory_messages")
    original_text: str = Field(..., description="Full original user message text before pruning")
    pruned_text: str = Field(..., description="Pruned/regularized text after processing (processed_user_msg)")
    text_embedding: Optional[List[float]] = Field(None, description="Embedding vector of original_text")


class UserSourceEntityEdge(Edge):
    """Edge connecting a UserSource node to an ExtractedEntity node (HAS_ORIGINAL_CONTENT).

    Semantics: the original user message contains/references this entity.
    Retrieval path: Entity → UserSource → original_text
    """
    pass


class PreferenceNode(BaseModel):
    """A persisted domain-scoped preference bucket."""

    model_config = ConfigDict(extra="ignore")

    id: str
    end_user_id: str
    domain: str
    subject: str
    situation_key: str
    mode: list[str]
    preference_text: list[str]
    preference_text_all: str | None = None
    status: Literal["active", "inactive"] = "active"
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def validate_aligned_items(self):
        if len(self.mode) != len(self.preference_text):
            raise ValueError("Preference node mode/text arrays have different lengths")
        return self
