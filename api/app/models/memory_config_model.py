from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.utils.datetime_utils import utcnow_naive
from app.db import Base


class MemoryConfig(Base):
    """记忆配置表 - 用于存储记忆系统的配置参数"""
    __tablename__ = "memory_config"
    __table_args__ = (
        CheckConstraint(
            "confidence_suspicious_threshold BETWEEN 0 AND 100",
            name="ck_memory_config_confidence_suspicious_threshold",
        ),
        CheckConstraint(
            "confidence_decay_half_life_days BETWEEN 1 AND 365",
            name="ck_memory_config_confidence_decay_half_life_days",
        ),
        CheckConstraint(
            "confidence_max_pending BETWEEN 10 AND 2000",
            name="ck_memory_config_confidence_max_pending",
        ),
        CheckConstraint(
            "memory_recall_limit BETWEEN 5 AND 50", name="ck_memory_config_memory_recall_limit"
        ),
        CheckConstraint(
            "entity_recall_limit BETWEEN 0 AND 10", name="ck_memory_config_entity_recall_limit"
        ),
        CheckConstraint(
            "personality_anchor_sync_cycle IN ('daily', 'weekly', 'manual')",
            name="ck_memory_config_personality_anchor_cycle",
        ),
        CheckConstraint(
            "char_length(personality_anchor_base_principles) <= 4000",
            name="ck_memory_config_personality_anchor_principles",
        ),
        CheckConstraint(
            "scene_merge_window_minutes BETWEEN 30 AND 1440",
            name="ck_memory_config_scene_merge_window",
        ),
        CheckConstraint(
            "temporal_chain_interval_minutes BETWEEN 15 AND 1440",
            name="ck_memory_config_temporal_chain_interval",
        ),
        CheckConstraint(
            "temporal_chain_rebuild_limit BETWEEN 50 AND 1000",
            name="ck_memory_config_temporal_chain_rebuild_limit",
        ),
    )

    # 主键
    config_id = Column(UUID(as_uuid=True), primary_key=True,  comment="配置ID")
    config_id_old = Column(Integer, nullable=True, comment="备份的配置ID")
    # 基本信息
    config_name = Column(String, nullable=False, comment="配置名称")
    config_desc = Column(String, nullable=True, comment="配置描述")

    # 组织信息
    workspace_id = Column(UUID(as_uuid=True), nullable=True, comment="工作空间ID")
    end_user_id = Column(String, nullable=True, comment="组ID")
    user_id = Column(String, nullable=True, comment="用户ID")
    apply_id = Column(String, nullable=True, comment="应用ID")
    
    # 本体场景关联
    scene_id = Column(UUID(as_uuid=True), nullable=True, comment="本体场景ID，关联ontology_scene表")

    # 模型选择（从workspace继承）
    llm_id = Column(String, nullable=True, comment="LLM模型配置ID")
    embedding_id = Column(String, nullable=True, comment="嵌入模型配置ID")
    rerank_id = Column(String, nullable=True, comment="重排序模型配置ID")
    vision_id = Column(String, nullable=True, comment="视觉模型配置ID")
    audio_id = Column(String, nullable=True, comment="语音模型配置ID")
    video_id = Column(String, nullable=True, comment="视频模型配置ID")

    # 记忆萃取引擎配置
    enable_llm_dedup_blockwise = Column(Boolean, default=True, comment="启用LLM决策去重")
    enable_llm_disambiguation = Column(Boolean, default=True, comment="启用LLM决策消歧")
    deep_retrieval = Column(Boolean, default=True, comment="深度检索开关")

    # 记忆检索引擎配置
    memory_recall_limit = Column(
        Integer, server_default=text("10"), nullable=False, comment="召回条数"
    )
    entity_recall_limit = Column(
        Integer, server_default=text("2"), nullable=False, comment="实体召回上限"
    )

    # 阈值配置 (0-1 之间的浮点数)
    t_type_strict = Column(Float, default=0.8, comment="类型严格阈值")
    t_name_strict = Column(Float, default=0.8, comment="名称严格阈值")
    t_overall = Column(Float, default=0.8, comment="综合阈值")

    # 状态配置
    state = Column(Boolean, default=False, comment="配置使用状态")
    is_default = Column(Boolean, default=False, comment="是否为工作空间默认配置")

    # 分块策略
    chunker_strategy = Column(String, default="RecursiveChunker", comment="分块策略")

    # 剪枝配置
    pruning_enabled = Column(Boolean, default=True, comment="是否启动智能语义剪枝")
    pruning_scene = Column(String, nullable=True, comment="智能剪枝场景：education/online_service/outbound")
    pruning_threshold = Column(Float, nullable=True, comment="智能语义剪枝阈值（0-0.9）")

    # 自我反思配置
    enable_self_reflexion = Column(Boolean, default=True, comment="是否启用自我反思")
    iteration_period = Column(String, default="3", comment="反思迭代周期")
    reflexion_range = Column(String, default="partial", comment="反思范围：部分/全部")
    baseline = Column(String, default="TIME", comment="基线：时间/事实/时间和事实")
    reflection_model_id = Column(String, nullable=True, comment="反思模型ID")
    memory_verify = Column(Boolean, default=True, comment="记忆验证")
    quality_assessment = Column(Boolean, default=True, comment="质量评估")

    # 遗忘引擎配置
    statement_granularity = Column(Integer, default=2, comment="陈述提取颗粒度，挡位 1/2/3")
    include_dialogue_context = Column(Boolean, default=False, comment="是否包含对话上下文")
    max_context = Column(Integer, default=1000, comment="对话语境中包含字符的最大数量")
    lambda_time = Column("lambda_time", Float, default=0.5, comment="最低保持度，0-1 小数")
    lambda_mem = Column("lambda_mem", Float, default=0.5, comment="遗忘率，0-1 小数")
    offset = Column("offset", Float, default=0.0, comment="偏移度，0-1 小数")
    
    # ACT-R 遗忘引擎配置
    decay_constant = Column(Float, default=0.5, comment="ACT-R衰减常数d，默认0.5")
    forgetting_threshold = Column(Float, default=0.3, comment="遗忘阈值，默认0.3")
    forgetting_interval_hours = Column(Integer, default=24, comment="遗忘周期间隔（小时），默认24")
    enable_llm_summary = Column(Boolean, default=True, comment="是否使用LLM生成摘要，默认True")
    max_merge_batch_size = Column(Integer, default=100, comment="单次最大融合节点对数，默认100")
    max_history_length = Column(Integer, default=100, comment="访问历史最大长度，默认100")
    min_days_since_access = Column(Integer, default=30, comment="最小未访问天数，默认30")
    
    # SceneSummary 场景边界配置
    scene_threshold = Column(Float, nullable=False, default=0.8, server_default="0.8", comment="Scene 连续性阈值")
    scene_history_window_size = Column(Integer, nullable=False, default=4, server_default="4", comment="BERT 历史 user 窗口")
    scene_min_turns = Column(Integer, nullable=False, default=2, server_default="2", comment="Scene 最小保护轮次")
    scene_max_turns = Column(Integer, nullable=False, default=10, server_default="10", comment="Scene 最大轮次")
    scene_idle_timeout_seconds = Column(Integer, nullable=False, default=86400, server_default="86400", comment="Scene 静默超时秒数")
    scene_min_chars_to_summary = Column(Integer, nullable=False, default=0, server_default="0", comment="SceneSummary 最小有效字符数")
    time_decay_penalty = Column(Float, nullable=False, default=0.1, server_default="0.1",comment="时间衰减惩罚（0-0.2），仅存储，暂不参与计算",)

    # SceneCommunity 配置（重建字段本期仅供接口读写）
    batch_trigger_count = Column(
        Integer, nullable=False, default=20, server_default="20",
        comment="SceneSummary 社区归类批量触发数量",
    )
    candidate_community_limit = Column(
        Integer, nullable=False, default=3, server_default="3",
        comment="单条 SceneSummary 的候选社区数量上限",
    )
    compare_all_same_category_communities = Column(
        Boolean, nullable=False, default=False, server_default=text("false"),
        comment="是否比较同一 L1 下全部已有 SceneCommunity",
    )
    rebuild_new_scene_community_count_enabled = Column(
        Boolean, nullable=False, default=True, server_default=text("true"),
        comment="是否按新增 SceneCommunity 数量触发重建（本期仅存储）",
    )
    rebuild_new_scene_community_count = Column(
        Integer, nullable=False, default=50, server_default="50",
        comment="SceneCommunity 重建新增数量（本期仅存储）",
    )
    rebuild_interval_enabled = Column(
        Boolean, nullable=False, default=True, server_default=text("true"),
        comment="是否按时间间隔触发 SceneCommunity 重建（本期仅存储）",
    )
    rebuild_interval_days = Column(
        Integer, nullable=False, default=1, server_default="1",
        comment="SceneCommunity 重建时间间隔天数（本期仅存储）",
    )

    # 情绪引擎配置
    emotion_enabled = Column(Boolean, default=True, comment="是否启用情绪提取")
    emotion_model_id = Column(String, nullable=True, comment="情绪分析专用模型ID")
    emotion_extract_keywords = Column(Boolean, default=True, comment="是否提取情绪关键词")
    emotion_min_intensity = Column(Float, default=0.1, comment="最小情绪强度阈值")
    emotion_enable_subject = Column(Boolean, default=True, comment="是否启用主体分类")

    # 预测推演引擎配置
    prediction_candidate_limit = Column(
        Integer, nullable=False, default=8, server_default="8",
        comment="进入Actor选择池的非主角候选实体数量上限",
    )
    prediction_participant_limit = Column(
        Integer, nullable=False, default=3, server_default="3",
        comment="实际参与推演的非主角Actor数量上限",
    )
    prediction_max_steps = Column(
        Integer, nullable=False, default=4, server_default="4",
        comment="单次预测推演最大Step数",
    )
    prediction_recall_limit = Column(
        Integer, nullable=False, default=20, server_default="20",
        comment="合并筛选后最终入选的记忆数量上限",
    )
    prediction_min_valid_memory_count = Column(
        Integer, nullable=False, default=3, server_default="3",
        comment="允许进入EvidenceGate语义判断的最低记忆数量",
    )
    prediction_embedding_min_similarity = Column(
        Float, nullable=False, default=0.7, server_default="0.7",
        comment="Embedding召回最低余弦相似度",
    )
    # Coding Agent 偏好引擎配置。系统默认关键词由代码维护，此处只保存自定义词。
    preference_engine_enabled = Column(
        Boolean, nullable=False, default=False, server_default=text("false"),
        comment="是否启用 Coding Agent 偏好处理器",
    )
    preference_custom_keywords = Column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"),
        comment="用户自定义偏好门禁关键词",
    )
    
    # 人格锚定引擎配置
    personality_anchor_enabled = Column(
        Boolean, nullable=False, default=False, server_default=text("false"),
        comment="是否启用人格锚定引擎",
    )
    personality_anchor_auto_solidify = Column(
        Boolean, nullable=False, default=False, server_default=text("false"),
        comment="是否自动固化低风险相处策略",
    )
    personality_anchor_read_metadata = Column(
        Boolean, nullable=False, default=False, server_default=text("false"),
        comment="是否允许读取用户metadata",
    )
    personality_anchor_read_preferences = Column(
        Boolean, nullable=False, default=False, server_default=text("false"),
        comment="是否允许读取用户偏好",
    )
    personality_anchor_sync_cycle = Column(
        String(16), nullable=False, default="daily", server_default="daily",
        comment="人格来源同步周期：daily/weekly/manual",
    )
    personality_anchor_base_principles = Column(
        Text, nullable=False,
        default="", server_default="",
        comment="人格基础身份与原则，最多4000字符，允许为空字符串",
    )

    # 时空维度记忆锚定配置
    spatiotemporal_enabled = Column(
        Boolean, nullable=False, default=True, server_default=text("true"),
        comment="是否启用时空锚定",
    )
    spatiotemporal_auto_extract = Column(
        Boolean, nullable=False, default=True, server_default=text("true"),
        comment="是否自动提取时空信息",
    )
    scene_merge_window_minutes = Column(
        Integer, nullable=False, default=120, server_default="120",
        comment="锚点归并时间窗（分钟）",
    )
    scene_location_normalize_enabled = Column(
        Boolean, nullable=False, default=True, server_default=text("true"),
        comment="是否归一化地点名称",
    )
    geo_coordinate_enabled = Column(
        Boolean, nullable=False, default=False, server_default=text("false"),
        comment="是否使用经纬度归并",
    )
    temporal_chain_enabled = Column(
        Boolean, nullable=False, default=True, server_default=text("true"),
        comment="是否维护时序链",
    )
    temporal_chain_interval_minutes = Column(
        Integer, nullable=False, default=60, server_default="60",
        comment="时序链重建周期（分钟）",
    )
    temporal_chain_rebuild_limit = Column(
        Integer, nullable=False, default=200, server_default="200",
        comment="单次重建锚点数上限",
    )

    scene_label_vocabulary = Column(
        JSONB(none_as_null=True),
        nullable=True,
        server_default=text(
            """'["工作与职业","学习与技能","健康与照护","财务与资产","居住与日常事务","人际与亲密关系","休闲与个人体验","其他"]'::jsonb"""
        ),
        comment="场景标签受控词表",
    )

    # 置信度动态校准引擎配置
    confidence_calibration_enabled = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    confidence_auto_adjust_by_usage = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    confidence_suspicious_threshold = Column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    confidence_decay_half_life_days = Column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    confidence_max_pending = Column(
        Integer, nullable=False, default=500, server_default=text("500")
    )
    confidence_pending_in_retrieval = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )

    # 时间戳
    created_at = Column(DateTime, default=utcnow_naive, comment="创建时间")
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive, comment="更新时间")

    def __repr__(self):
        return f"<MemoryConfig(config_id={self.config_id}, config_name={self.config_name})>"
