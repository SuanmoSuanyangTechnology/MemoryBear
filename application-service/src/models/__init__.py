"""Aggregate entry point for the app-domain tables: importing this package
registers all 40 tables plus the FK anchors in `ServiceBase.metadata`.
"""

from . import fk_anchors  # noqa: F401  FK anchors for the five cross-domain key targets
from .agent_app_config_model import AgentConfig
from .agent_execution_model import AgentExecution
from .annotation_model import AppAnnotation, AppAnnotationHitLog, AppAnnotationSetting, HitLogSource
from .app_asset_model import (
    AppAsset,
    AppAssetInstallation,
    AppCategory,
    AssetStatus,
    InstallSource,
    InstallStatus,
    LinkMode,
    ShareMode,
)
from .app_dsh_review_model import AppDshReview
from .app_model import App, AppStatus, AppType, AppVisibility, IconType
from .app_release_model import AppRelease
from .appshare_model import AppShare
from .conversation_model import Conversation, ConversationContextState, ConversationDetail, Message
from .conversation_share_model import ConversationShare
from .document_model import Document
from .end_user_info_model import EndUserInfo
from .end_user_model import EndUser, EndUserMerge
from .file_metadata_model import FileMetadata
from .file_model import File
from .generic_file_model import GenericFile
from .knowledge_model import Knowledge
from .knowledgeshare_model import KnowledgeShare
from .mcp_market_config_model import McpMarketConfig
from .mcp_market_model import McpMarket
from .message_feedback_model import MessageFeedback
from .message_report_model import MessageReport, MessageReportType
from .model_usage_record import ModelUsageRecord
from .models_model import (
    LoadBalanceStrategy,
    Modality,
    ModelApiKey,
    ModelBase,
    ModelCapability,
    ModelChannel,
    ModelConfig,
    ModelFeature,
    ModelProvider,
    ModelType,
)
from .multi_agent_model import (
    AgentInvocation,
    AggregationStrategy,
    MultiAgentConfig,
    OrchestrationMode,
)
from .prompt_optimizer_model import (
    PromptHistory,
    PromptOptimizerSession,
    PromptOptimizerSessionHistory,
    RoleType,
)
from .release_share_model import ReleaseShare
from .skill_model import Skill
from .skill_package_model import SkillFile, SkillPackage, SkillPlugin
from .tool_model import (
    AuthType,
    BuiltinToolConfig,
    CustomToolConfig,
    ExecutionStatus,
    MCPSourceChannel,
    MCPToolConfig,
    ToolConfig,
    ToolExecution,
    ToolStatus,
    ToolType,
    WorkflowToolConfig,
)
from .user_model import User
from .workflow_model import (
    WorkflowConfig,
    WorkflowExecution,
    WorkflowNodeCache,
    WorkflowNodeExecution,
)
from .workspace_model import (
    Workspace,
    WorkspaceDefaultModelPreset,
    WorkspaceMember,
    WorkspaceRole,
)

__all__ = [
    "AgentConfig",
    "AgentExecution",
    "AgentInvocation",
    "AggregationStrategy",
    "App",
    "AppAnnotation",
    "AppAnnotationHitLog",
    "AppAnnotationSetting",
    "AppAsset",
    "AppAssetInstallation",
    "AppDshReview",
    "AppRelease",
    "AppShare",
    "AppStatus",
    "AppType",
    "AppVisibility",
    "AssetStatus",
    "AuthType",
    "BuiltinToolConfig",
    "Conversation",
    "ConversationContextState",
    "ConversationDetail",
    "ConversationShare",
    "CustomToolConfig",
    "Document",
    "EndUser",
    "EndUserInfo",
    "EndUserMerge",
    "ExecutionStatus",
    "File",
    "FileMetadata",
    "GenericFile",
    "HitLogSource",
    "IconType",
    "Knowledge",
    "KnowledgeShare",
    "LoadBalanceStrategy",
    "MCPSourceChannel",
    "MCPToolConfig",
    "McpMarket",
    "McpMarketConfig",
    "Message",
    "MessageFeedback",
    "MessageReport",
    "MessageReportType",
    "Modality",
    "ModelApiKey",
    "ModelBase",
    "ModelCapability",
    "ModelChannel",
    "ModelConfig",
    "ModelFeature",
    "ModelProvider",
    "ModelType",
    "ModelUsageRecord",
    "MultiAgentConfig",
    "OrchestrationMode",
    "PromptHistory",
    "PromptOptimizerSession",
    "PromptOptimizerSessionHistory",
    "ReleaseShare",
    "RoleType",
    "Skill",
    "SkillFile",
    "SkillPackage",
    "SkillPlugin",
    "ToolConfig",
    "ToolExecution",
    "ToolStatus",
    "ToolType",
    "User",
    "WorkflowConfig",
    "WorkflowExecution",
    "WorkflowNodeCache",
    "WorkflowNodeExecution",
    "WorkflowToolConfig",
    "Workspace",
    "WorkspaceDefaultModelPreset",
    "WorkspaceMember",
    "WorkspaceRole",
]
