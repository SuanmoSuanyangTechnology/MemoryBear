export type NotificationMessageTab = 'all' | 'notification' | 'alert';
export type NotificationCategory = 'notification' | 'alert';
export type NotificationType = 'system' | 'announcement' | 'activity' | 'alert' | (string & {});
export type NotificationPriority = 'normal' | 'important' | 'pinned' | (string & {});
export type NotificationStatus =
  | 'draft'
  | 'pending_approval'
  | 'publishing'
  | 'scheduled'
  | 'published'
  | 'expired'
  | 'withdrawn';
export type DisplayForm = 'in_app' | 'banner' | 'modal' | 'confirmation';
export type AlertSeverity = 'P0' | 'P1' | 'P2' | 'P3';
export type AlertLifecycleStatus = 'firing' | 'acknowledged' | 'silenced' | 'resolved' | 'unresolved';

export interface NotificationMessage {
  id: string;
  title: string;
  type: NotificationType;
  version: number;
  published_at: number | null;
  requires_confirmation: boolean;
  summary: string | null;
  priority: NotificationPriority;
  category: NotificationCategory;
  is_pinned: boolean;
  reminded_at: number | null;
  workspace_id: string | null;
  workspace_name: string | null;
  alert_metric: string | null;
  alert_severity: AlertSeverity | null;
  alert_status: AlertLifecycleStatus | string | null;
  task_result: string | null;
  trigger_count: number | null;
  first_fired_at: number | null;
  last_fired_at: number | null;
  resolved_at: number | null;
  display_forms: DisplayForm[];
  expire_at: number | null;
  is_read: boolean;
  is_confirmed: boolean;
  read_at: number | null;
  /** Detail-only fields populated by GET /notifications/{notification_id} */
  content?: string | null;
  affected_object?: string | null;
  impact?: string | null;
  progress?: string | null;
  suggestion?: string | null;
}

export interface NotificationDetail extends NotificationMessage {
  content: string;
  affected_object: string | null;
  impact: string | null;
  progress: string | null;
  suggestion: string | null;
}

export interface BannerMessage {
  id: string;
  title: string;
  summary: string | null;
  type: NotificationType;
  priority: NotificationPriority;
  version: number;
  theme?: string;
  published_at: number | null;
  requires_confirmation: boolean;
}

export interface ModalMessage {
  id: string;
  title: string;
  content: string;
  type: NotificationType;
  priority: NotificationPriority;
  version: number;
  published_at: number | null;
  requires_confirmation: boolean;
}

export interface NotificationStats {
  total: number;
  notification: number;
  alert: number;
  unresolved_alert_count: number;
  has_more: boolean;
}

export interface NotificationReadAllResponse {
  marked: number;
  unread: NotificationStats | null;
  cursor?: string;
}

export interface NotificationSyncPayload {
  cursor: string;
  changed: boolean;
  refresh_list?: boolean;
  server_time?: number | null;
  unread?: NotificationStats | null;
  banners?: BannerMessage[];
  modals?: ModalMessage[];
}

export type NotificationMessagesFilter = {
  tab: NotificationMessageTab;
  is_read?: boolean;
};

export interface PaginationState {
  page: number;
  pageSize: number;
  hasMore: boolean;
  loadingMore: boolean;
  has_more: boolean;
  total: number;
}

export interface MarkAllReadResult {
  ok: boolean;
  marked: number;
  status?: number | null;
  staleSnapshot?: boolean;
}

export interface MarkModalsReadResult {
  marked: number;
  failed: number;
}

export interface FetchMessagesOptions {
  preserveOnError?: boolean;
}

export interface NotificationState {
  scopeKey: string;
  scopeEpoch: number;
  messages: NotificationMessage[];
  notificationStats: NotificationStats;
  loading: boolean;
  error: string | null;
  errorStatus: number | null;
  bannerMessages: BannerMessage[];
  modalMessages: ModalMessage[];
  dismissedModals: Record<string, number>;
  pagination: PaginationState;
  lastFilter: NotificationMessagesFilter | null;
  readSnapshot: string | null;
  cursor: string | null;
  syncRefreshTick: number;
  markingAllRead: boolean;

  setScope: (scopeKey: string) => void;
  reset: () => void;
  fetchMessages: (
    filter?: NotificationMessagesFilter,
    options?: FetchMessagesOptions,
  ) => Promise<boolean>;
  loadMore: () => Promise<void>;
  markItemReadLocally: (id: string, detail?: Partial<NotificationMessage>) => void;
  markAllAsRead: (tab: NotificationMessageTab) => Promise<MarkAllReadResult>;
  closeBanner: (id: string) => Promise<void>;
  dismissModals: (modals: Array<{ id: string; version: number }>) => void;
  markModalsRead: (modals: Array<{ id: string; version: number }>) => Promise<MarkModalsReadResult>;
  syncNow: (useCursor?: boolean) => Promise<void>;

  applyNotificationSync: (payload: NotificationSyncPayload) => void;
  acquireRealtimeHost: () => void;
  releaseRealtimeHost: () => void;
  setupRealtime: (scopeKey: string) => void;
  teardownRealtime: () => void;
}
