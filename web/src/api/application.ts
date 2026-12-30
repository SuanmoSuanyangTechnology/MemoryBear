import { request } from '@/utils/request'
import type { Application, ApplicationModalData } from '@/views/ApplicationManagement/types'
import type {
  Config,
  MultiAgentConfigUpdate,
  AppSharingForm,
  AnnotationSettingForm,
  AnnotationForm,
  ReleaseModalData,
  SharePreviewData,
} from '@/views/ApplicationConfig/types'
import { handleSSE, type SSEMessage } from '@/utils/stream'
import type { QueryParams, ReportMessageData } from '@/views/Conversation/types'
import type { WorkflowConfig } from '@/views/Workflow/types'
import type { WorkflowToolForm } from '@/views/ToolManagement/components/PublishAsToolModal'

// Application list
export const getApplicationListUrl = '/apps'
export const getApplicationList = (data: Record<string, unknown>) => {
  return request.get(getApplicationListUrl, data)
}
// Get application config
export const getApplicationConfig = (id: string) => {
  return request.get(`/apps/${id}/config`)
}
// Get multi-agent config
export const getMultiAgentConfig = (id: string) => {
  return request.get(`/apps/${id}/multi-agent`)
}
// Get workflow config
export const getWorkflowConfig = (id: string) => {
  return request.get(`/apps/${id}/workflow`)
}
// Application details
export const getApplication = (id: string) => {
  return request.get<Application>(`/apps/${id}`)
}
// Update application
export const updateApplication = (id: string, values: ApplicationModalData & { config_version: number }) => {
  return request.put<Application>(`/apps/${id}`, values)
}
// Create application
export const addApplication = (values: ApplicationModalData) => {
  return request.post('/apps', values)
}
// Save agent config
export const saveAgentConfig = (app_id: string, values: Config & { config_version: number }) => {
  return request.put<Config>(`/apps/${app_id}/config`, values)
}
// Save multi-agent config
export const saveMultiAgentConfig = (app_id: string, values: MultiAgentConfigUpdate & { config_version: number }) => {
  return request.put<Config>(`/apps/${app_id}/multi-agent`, values)
}
// Save workflow config
export const saveWorkflowConfig = (app_id: string, values: WorkflowConfig & { config_version: number }) => {
  return request.put<WorkflowConfig>(`/apps/${app_id}/workflow`, values)
}
// Model comparison test run
export const runCompare = (app_id: string, values: Record<string, unknown>, onMessage?: (data: SSEMessage[]) => void, onAbort?: (abort: () => void) => void) => {
  return handleSSE(`/apps/${app_id}/draft/run/compare`, values, onMessage, undefined, onAbort)
}
// Test run
export const draftRun = (app_id: string, values: Record<string, unknown>, onMessage?: (data: SSEMessage[]) => void, onAbort?: (abort: () => void) => void) => {
  return handleSSE(`/apps/${app_id}/draft/run`, values, onMessage, undefined, onAbort)
}
// Re-run the draft and regenerate the assistant response
export const draftRunRegenerate = (app_id: string, message_id: string, onMessage?: (data: SSEMessage[]) => void, onAbort?: (abort: () => void) => void) => {
  return handleSSE(`/apps/${app_id}/messages/${message_id}/regenerate`, { stream: true }, onMessage, undefined, onAbort)
}
// Switch to another version of a message via the version switcher
export const draftRunSwitchMessageVersion = (app_id: string, message_id: string, version: number) => {
  return request.post(`/apps/${app_id}/messages/${message_id}/switch-version/${version}/branch`)
}
// Favorite - Trial Run
export const draftRunFavoriteMessage = (app_id: string, message_id: string) => {
  return request.post(`/apps/${app_id}/messages/${message_id}/favorite`)
}
// Like/Dislike AI response - Trial Run
export const draftRunFeedbackMessage = (app_id: string, message_id: string, data: { feedback_type: 'like' | 'dislike' }) => {
  return request.post(`/apps/${app_id}/messages/${message_id}/feedback`, data)
}
// Delete single message - Trial Run
export const draftRunDeleteMessage = (app_id: string, message_id: string) => {
  return request.delete(`/apps/${app_id}/messages/${message_id}`)
}
// Report content in message - Trial Run
export const draftRunReportMessage = (app_id: string, message_id: string, data: ReportMessageData) => {
  return request.post(`/apps/${app_id}/messages/${message_id}/report`, data)
}
// Delete application
export const deleteApplication = (app_id: string) => {
  return request.delete(`/apps/${app_id}`)
}
// Release version list
export const getReleaseList = (app_id: string) => {
  return request.get(`/apps/${app_id}/releases`)
}
// Publish release
export const publishRelease = (app_id: string, values: ReleaseModalData) => {
  return request.post(`/apps/${app_id}/publish`, values)
}
// Get current release name and icon
export const getCurrentRelease = (app_id: string) => {
  return request.get(`/apps/${app_id}/release/display_info`)
}
// Rollback release
export const rollbackRelease = (app_id: string, version: string) => {
  return request.post(`/apps/${app_id}/rollback/${version}`)
}
// Share release
export const shareRelease = (app_id: string, release_id: string) => {
  return request.post(`/apps/${app_id}/releases/${release_id}/share`, {
    "is_enabled": true,
    "require_password": false,
    "allow_embed": true
  })
}
// Get conversation history
export const getConversationHistory = (shareToken: string, data: { page: number; pagesize: number }) => {
  return request.get(`/public/share/conversations`, data, {
    headers: {
      'Authorization': `Bearer ${shareToken}`
    }
  })
}
// Send conversation
export const sendConversation = (values: QueryParams, onMessage: (data: SSEMessage[]) => void, shareToken: string, onAbort?: (abort: () => void) => void) => {
  return handleSSE(`/public/share/chat`, values, onMessage, {
    headers: {
      'Authorization': `Bearer ${shareToken}`
    }
  }, onAbort)
}
// Get conversation details
export const getConversationDetail = (shareToken: string, conversation_id: string, params?: { page?: number; pagesize?: number }) => {
  return request.get(`/public/share/conversations/${conversation_id}`, params ?? {}, {
    headers: {
      'Authorization': `Bearer ${shareToken}`
    }
  })
}
// Like/Dislike AI response
export const feedbackMessage = (shareToken: string, message_id: string, data: { feedback_type: 'like' | 'dislike' }) => {
  return request.post(`/public/share/messages/${message_id}/feedback`, data, {
    headers: {
      'Authorization': `Bearer ${shareToken}`
    }
  })
}
// Experience session - Human intervention trigger
export const interventionsSubmit = (share_token: string, execution_id: string, data: { node_id: string; action_id: string; }) => {
  return request.post(`/public/share/workflow/interventions/${execution_id}/submit`, data, {
    headers: {
      'Authorization': `Bearer ${share_token}`
    }
  })
}
// Restore SSE stream + Submit action
export const interventionsResumeSubmit = (share_token: string, execution_id: string, data: { node_id: string; action_id: string; }, onMessage?: (data: SSEMessage[]) => void) => {
  return handleSSE(`/public/share/workflow/interventions/${execution_id}/resume-submit`, data, onMessage, {
    headers: {
      'Authorization': `Bearer ${share_token}`
    }
  })
}
// Favorite session
export const favoriteMessage = (share_token: string, message_id: string) => {
  return request.post(`/public/share/messages/${message_id}/favorite`, {}, {
    headers: {
      'Authorization': `Bearer ${share_token}`
    }
  })
}
// Experience session - Human intervention trigger
export const appInterventionsSubmit = (app_id: string, execution_id: string, data: {
  node_id: string;
  action_id: string;
  form_data: Record<string, string>
}) => {
  return request.post(`/apps/${app_id}/workflow/interventions/${execution_id}/submit`, data)
}

// Get share token
export const getShareToken = (share_token: string, user_id: string) => {
  return request.post(`/public/share/${share_token}/token`, { user_id })
}
// Copy application
export const copyApplication = (app_id: string, new_name?: string) => {
  return request.post(`/apps/${app_id}/copy`, { new_name })
}
// Data statistics
export const getAppStatistics = (app_id: string, data: { start_date: number; end_date: number; }) => {
  return request.get(`/apps/${app_id}/statistics`, data)
}
// Upload workflow and analyze compatibility
export const importWorkflow = (formData: FormData) => {
  return request.uploadFile(`/apps/workflow/import`, formData)
}
// Complete workflow import
export const completeImportWorkflow = (data: { temp_id: string; name?: string; description?: string }) => {
  return request.post(`/apps/workflow/import/save`, data)
}
// Get experience config
export const getExperienceConfig = (shareToken: string) => {
  return request.get(`/public/share/config`, {}, {
    headers: {
      'Authorization': `Bearer ${shareToken}`
    }
  })
}
// Generate conversation share link
export const generateShareLink = (shareToken: string, conversation_id: string, data: { allow_copy: boolean; password?: string; expire_hours?: number }) => {
  return request.post(`/public/share/conversations/${conversation_id}/share`, data, {
    headers: {
      'Authorization': `Bearer ${shareToken}`
    }
  })
}
// Access conversation via share link
export const accessShareConversation = (share_uuid: string) => {
  return request.get(`/apps/share/${share_uuid}`)
}
// Delete single message
export const deleteConversationMessage = (shareToken: string, message_id: string) => {
  return request.delete(`/public/share/messages/${message_id}`, {
    headers: {
      'Authorization': `Bearer ${shareToken}`
    }
  })
}
// Get report type enum
export const reportTypesUrl = `/apps/enums/message_report_types`
export const getReportTypes = () => {
  return request.get(reportTypesUrl)
}
// Report content in message
export const reportMessage = (shareToken: string, message_id: string, data: ReportMessageData) => {
  return request.post(`/public/share/messages/${message_id}/report`, data, {
    headers: {
      'Authorization': `Bearer ${shareToken}`
    }
  })
}
// Regenerate AI response
export const regenerateMessage = (
  message_id: string,
  values: QueryParams,
  onMessage: (data: SSEMessage[]) => void,
  shareToken: string,
  onAbort?: (abort: () => void) => void
) => {
  return handleSSE(`/public/share/messages/${message_id}/regenerate`, values, onMessage, {
    headers: {
      'Authorization': `Bearer ${shareToken}`
    }
  }, onAbort)
}
// Switch to specified version message
export const switchMessageVersion = (shareToken: string, message_id: string, version: number) => {
  return request.post(`/public/share/messages/${message_id}/switch-version/${version}`, { version }, {
    headers: {
      'Authorization': `Bearer ${shareToken}`
    }
  })
}
// Get workspace API call statistics
export const getWorkspaceApiStatistics = (data: { start_date: number; end_date: number; }) => {
  return request.get(`/apps/workspace/api-statistics`, data)
}
// Export application
export const appExport = (app_id: string, appName: string, data?: { release_id: string }) => {
  return request.getDownloadFile(`/apps/${app_id}/export`, `${appName}.yaml`, data)
}
// Import application
export const appImport = (formData: FormData) => {
  return request.uploadFile(`/apps/import`, formData)
}

// Share application
export const appSharing = (app_id: string, data: AppSharingForm) => {
  return request.post<{ community_market: { status: string; error?: string | null; retryable?: boolean } }>(`/apps/${app_id}/share`, data)
}
// Share preview
export const getSharePreview = (app_id: string, release_id?: string) => {
  return request.get<SharePreviewData>(`/apps/${app_id}/share/preview`, release_id ? { release_id } : undefined)
}
// Get my shared application records
export const getMySharedOutListUrl = '/apps/my-shared-out'
export const mySharedOutList = (data?: { page?: number; pagesize?: number; }) => {
  return request.get(getMySharedOutListUrl, data)
}
// Get sharing records for a specific application
export const getAppShares = (app_id: string) => {
  return request.get(`/apps/${app_id}/shares`)
}
// Cancel a single share (source side operation)
export const cancelShare = (asset_id: string) => {
  return request.delete(`/apps/assets/${asset_id}`)
}
// Resource Center · Update Share Permission
export const switchSharePermission = (asset_id: string, data?: { share_mode: 'readonly' | 'editable'; }) => {
  return request.put(`/apps/assets/${asset_id}`, data)
}
// Cancel all shares under a workspace (source side operation)
export const cancelSpaceShare = (target_workspace_id?: string) => {
  return request.delete(`/apps/share/${target_workspace_id}`)
}
// Remove shared application (recipient side operation)
export const deleteSpaceShare = (app_id?: string) => {
  return request.delete(`/apps/${app_id}/shared`)
}
// Application conversation logs
export const getAppLogsUrl = (app_id: string) => `/apps/${app_id}/logs`
export const getPureWorkflowAppLogsUrl = (app_id: string) => `/apps/${app_id}/workflow-executions`
// Get full conversation message history
export const getAppLogDetail = (app_id: string, conversation_id: string, params?: { page?: number; pagesize?: number }) => {
  return request.get(`/apps/${app_id}/logs/${conversation_id}`, params ?? {})
}
export const getPureWorkflowAppLogDetail = (app_id: string, execution_id: string) => {
  return request.get(`/apps/${app_id}/workflow-executions/${execution_id}`)
}
// Reset agent model config to default
export const resetAppModelConfig = (app_id: string) => {
  return request.get(`/apps/${app_id}/model/parameters/default`)
}
// Single node test run
export const nodeRun = (app_id: string, node_id: string, values: Record<string, unknown>) => {
  return request.post(`/apps/${app_id}/workflow/nodes/${node_id}/run`, values)
}
// Rerun based on the latest single node debug input
export const nodeRunWithCache = (app_id: string, node_id: string, values: Record<string, unknown>) => {
  return request.post(`/apps/${app_id}/workflow/nodes/${node_id}/rerun`, values)
}
// Configure annotation settings
export const updateAnnotationsSettings = (app_id: string, data: AnnotationSettingForm) => {
  return request.put(`/apps/${app_id}/annotations/settings`, data)
}
// Get current application annotation settings
export const getAnnotationsSettings = (app_id: string) => {
  return request.get(`/apps/${app_id}/annotations/settings`)
}
// Get annotation list
export const getAnnotationsListUrl = (app_id: string) => `/apps/${app_id}/annotations`
export const getAnnotationsList = (app_id: string, data: { search?: string, page?: number, pagesize?: number }) => {
  return request.get(getAnnotationsListUrl(app_id), data)
}
// Create QA annotation pair
export const createAnnotations = (app_id: string, data: AnnotationForm) => {
  return request.post(`/apps/${app_id}/annotations`, data)
}
// Edit annotation pair
export const editAnnotations = (app_id: string, annotation_id: string, data: AnnotationForm) => {
  return request.put(`/apps/${app_id}/annotations/${annotation_id}`, data)
}
// Delete annotation
export const deleteAnnotations = (app_id: string, annotation_id: string) => {
  return request.delete(`/apps/${app_id}/annotations/${annotation_id}`)
}
// Batch delete all annotations
export const deleteAllAnnotations = (app_id: string) => {
  return request.delete(`/apps/${app_id}/annotations`)
}
// Batch export annotations (CSV / JSON)
export const exportAnnotation = (app_id: string, format: 'csv' | 'json') => {
  return request.getDownloadFile(`/apps/${app_id}/annotations/export?format=${format}`, `annotations.${format}`)
}
// Batch import annotations (CSV)
export const importAnnotation = (app_id: string, formData: FormData) => {
  return request.uploadFile(`/apps/${app_id}/annotations/import`, formData)
}
// Get annotation hit history
export const getAnnotationHitHistoryUrl = (app_id: string, annotation_id: string) => `/apps/${app_id}/annotations/${annotation_id}/hit-logs`
export const getAnnotationHitHistory = (app_id: string, annotation_id: string) => {
  return request.get(getAnnotationHitHistoryUrl(app_id, annotation_id))
}

// Preview workflow tool input and output parameters when publishing as tool
export const previewWorkflowToolParams = (app_id: string) => {
  return request.get(`/apps/${app_id}/publish_tool/preview`)
}
// Publish workflow as tool
export const workflowPublishAsTool = (app_id: string, data: WorkflowToolForm) => {
  return request.post(`/apps/${app_id}/publish_tool`, data)
}
// Get Workflow Debug State
export const getWorkflowDebugState = (app_id: string) => {
  return request.get(`/apps/${app_id}/workflow/debug/state`)
}
// Get workflow node last run details
export const getWorkflowNodeLastRunDetail = (app_id: string, node_id: string) => {
  return request.get(`/apps/${app_id}/workflow/nodes/${node_id}/last_run`)
}
// Update node cache
export const updateWorkflowNodeCache = (app_id: string, node_id: string, data: Record<string, unknown>) => {
  return request.put(`/apps/${app_id}/workflow/nodes/${node_id}/cache`, data)
}
// Clear cache
export const clearWorkflowCache = (app_id: string) => {
  return request.post(`/apps/${app_id}/workflow/cache/reset`)
}
// Community Market · Application and Operation Records
export const appExternalCatalog = (data: {
  /**
   * Local resource ID.
   */
  resource_id: string;
  /**
   * Resource type.
   */
  resource_type: string;
}) => {
  return request.get(`/external-catalog/publications`, data)
}
// Community Market · Withdraw Submission
export const appPublicationWithdraw = (id: string) => {
  return request.post(`/external-catalog/publications/${id}/withdraw`)
}
// Community Market · Delist
export const appPublicationDelist = (market_resource_id: string, data?: { delist_reason?: string }) => {
  return request.post(`/external-catalog/resources/${market_resource_id}/delist`, data)
}
// Community Market · Publisher Relist
export const appPublicationRelist = (market_resource_id: string, data: { version: string; relist_note?: string }) => {
  return request.post(`/external-catalog/resources/${market_resource_id}/relist`, data)
}
// Community Market · Publisher Restorable Versions List
export const resourcesVersionListUrl = (market_resource_id: string) => `/external-catalog/resources/${market_resource_id}/versions`
export const resourcesVersionList = (market_resource_id: string) => {
  return request.get(resourcesVersionListUrl(market_resource_id))
}
