import type {
  BannerMessage,
  ModalMessage,
  NotificationCategory,
  NotificationMessage,
  NotificationStats,
  NotificationSyncPayload,
  PaginationState,
} from './types';

interface PageMeta {
  page?: number;
  pagesize?: number;
  page_size?: number;
  total?: number;
  hasnext?: boolean;
  has_next?: boolean;
  has_more?: boolean;
}

interface NotificationListResponse {
  items?: NotificationMessage[];
  list?: NotificationMessage[];
  records?: NotificationMessage[];
  data?: NotificationMessage[] | NotificationListResponse;
  page?: PageMeta;
  total?: number;
  has_more?: boolean;
  has_next?: boolean;
  read_snapshot?: string | null;
}

export interface PaginatedMessages {
  messages: NotificationMessage[];
  hasMore: boolean;
  page: number;
  pageSize: number;
  total: number;
  has_more: boolean;
  readSnapshot: string | null;
}

export const NOTIFICATION_PAGE_SIZE = 20;

const MODAL_DISMISSED_STORAGE_PREFIX = 'memorybear.notification.dismissedModals:';
const MAX_DISMISSED_MODALS = 500;
const MAX_IDENTIFIER_LENGTH = 256;
const MAX_SYNC_COLLECTION_SIZE = 500;

export const isRecord = (value: unknown): value is Record<string, unknown> =>
  Boolean(value) && typeof value === 'object' && !Array.isArray(value);

const isSafeIdentifier = (value: unknown): value is string =>
  typeof value === 'string'
  && value.length > 0
  && value.length <= MAX_IDENTIFIER_LENGTH;

const isFiniteNumber = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value);

const isBannerCollection = (value: unknown): value is BannerMessage[] => {
  if (!Array.isArray(value) || value.length > MAX_SYNC_COLLECTION_SIZE) return false;
  return value.every((item) => (
    isRecord(item)
    && isSafeIdentifier(item.id)
    && typeof item.title === 'string'
    && (item.summary === undefined || item.summary === null || typeof item.summary === 'string')
  ));
};

const isModalCollection = (value: unknown): value is ModalMessage[] => {
  if (!Array.isArray(value) || value.length > MAX_SYNC_COLLECTION_SIZE) return false;
  return value.every((item) => (
    isRecord(item)
    && isSafeIdentifier(item.id)
    && typeof item.title === 'string'
    && typeof item.content === 'string'
  ));
};

export const normalizeStats = (value: unknown): NotificationStats | null => {
  if (!isRecord(value)) return null;
  if (!isFiniteNumber(value.total)) return null;
  const notification = isFiniteNumber(value.notification) ? value.notification : 0;
  const alert = isFiniteNumber(value.alert) ? value.alert : 0;
  const unresolvedAlertCount = isFiniteNumber(value.unresolved_alert_count)
    ? value.unresolved_alert_count
    : 0;
  return {
    total: value.total,
    notification,
    alert,
    unresolved_alert_count: unresolvedAlertCount,
    has_more: Boolean(value.has_more),
  };
};

export const emptyStats = (): NotificationStats => ({
  total: 0,
  notification: 0,
  alert: 0,
  unresolved_alert_count: 0,
  has_more: false,
});

export const emptyPagination = (
  pageSize: number = NOTIFICATION_PAGE_SIZE,
): PaginationState => ({
  page: 1,
  pageSize,
  hasMore: false,
  loadingMore: false,
  total: 0,
  has_more: false,
});

export const getMessageCategory = (message: Partial<NotificationMessage>): NotificationCategory => {
  if (message.category === 'alert' || message.category === 'notification') {
    return message.category;
  }
  if (message.type === 'alert' || message.alert_metric || message.alert_severity) {
    return 'alert';
  }
  return 'notification';
};

export const isAlertUnresolved = (message: Partial<NotificationMessage>): boolean => {
  if (getMessageCategory(message) !== 'alert') return false;
  const status = message.alert_status;
  return typeof status === 'string' && status.length > 0 && status !== 'resolved';
};

export const isMessagePinned = (message: Partial<NotificationMessage>): boolean => {
  return Boolean(
    message.is_pinned
    || message.priority === 'pinned'
    || message.priority === 'important',
  );
};

export const extractPaginatedMessages = (
  response: unknown,
  requestedPageSize: number = NOTIFICATION_PAGE_SIZE,
): PaginatedMessages => {
  const empty: PaginatedMessages = {
    messages: [],
    hasMore: false,
    page: 1,
    pageSize: requestedPageSize,
    total: 0,
    has_more: false,
    readSnapshot: null,
  };

  if (Array.isArray(response)) {
    const messages = response as NotificationMessage[];
    return {
      ...empty,
      messages,
      hasMore: messages.length >= requestedPageSize,
      total: messages.length,
    };
  }

  if (!isRecord(response)) return empty;
  const root = response as NotificationListResponse & Record<string, unknown>;
  let payload: NotificationListResponse = root;
  if (isRecord(root.data)) {
    payload = root.data as NotificationListResponse;
  } else if (Array.isArray(root.data)) {
    const messages = root.data as NotificationMessage[];
    const pageMeta = isRecord(root.page) ? root.page as PageMeta : undefined;
    return {
      ...empty,
      messages,
      page: isFiniteNumber(pageMeta?.page) ? pageMeta.page : 1,
      pageSize: isFiniteNumber(pageMeta?.pagesize) ? pageMeta.pagesize : requestedPageSize,
      total: isFiniteNumber(pageMeta?.total) ? pageMeta.total : messages.length,
      hasMore: Boolean(pageMeta?.hasnext ?? pageMeta?.has_next),
      has_more: Boolean(root.has_more),
      readSnapshot: typeof root.read_snapshot === 'string' && root.read_snapshot.trim()
        ? root.read_snapshot.trim()
        : null,
    };
  }

  const messages = (
    Array.isArray(payload.items) ? payload.items
    : Array.isArray(payload.list) ? payload.list
    : Array.isArray(payload.records) ? payload.records
    : []
  ) as NotificationMessage[];

  const has_more = Boolean(payload.has_more);
  const pageMeta = isRecord(payload.page) ? payload.page as PageMeta : undefined;
  const page = isFiniteNumber(pageMeta?.page) ? pageMeta.page : 1;
  const pageSize = isFiniteNumber(pageMeta?.pagesize)
    ? pageMeta.pagesize
    : isFiniteNumber(pageMeta?.page_size)
      ? pageMeta.page_size
      : requestedPageSize;
  const total = isFiniteNumber(pageMeta?.total)
    ? pageMeta.total
    : isFiniteNumber(payload.total)
      ? payload.total
      : messages.length;

  const hasMore = pageMeta
    ? typeof pageMeta.hasnext === 'boolean'
      ? pageMeta.hasnext
      : typeof pageMeta.has_next === 'boolean'
        ? pageMeta.has_next
        : typeof pageMeta.has_more === 'boolean'
          ? pageMeta.has_more
          : messages.length >= pageSize
    : typeof payload.has_next === 'boolean'
      ? payload.has_next
      : false;

  const readSnapshot = typeof payload.read_snapshot === 'string' && payload.read_snapshot.trim()
    ? payload.read_snapshot.trim()
    : null;

  return { messages, hasMore, page, pageSize, total, has_more, readSnapshot };
};

export const isNotificationSyncPayload = (
  value: unknown,
): value is NotificationSyncPayload => {
  if (!isRecord(value)) return false;
  if (typeof value.cursor !== 'string' || value.cursor.length > 4_096) return false;
  if (typeof value.changed !== 'boolean') return false;

  if (value.unread !== undefined && value.unread !== null) {
    if (!normalizeStats(value.unread)) return false;
  }

  if (value.banners !== undefined && value.banners !== null && !isBannerCollection(value.banners)) {
    return false;
  }

  if (value.modals !== undefined && value.modals !== null && !isModalCollection(value.modals)) {
    return false;
  }

  return true;
};

export const buildNotificationScopeKey = (user: Record<string, unknown> | null | undefined): string => {
  if (!user || !isRecord(user)) return '';
  const userId = typeof user.id === 'string' ? user.id.trim() : '';
  if (!userId) return '';
  const tenantId = typeof user.tenant_id === 'string'
    ? user.tenant_id.trim()
    : typeof user.current_tenant_id === 'string'
      ? user.current_tenant_id.trim()
      : '';
  return `${tenantId}:${userId}`;
};

const dismissedStorageKey = (scopeKey: string) =>
  `${MODAL_DISMISSED_STORAGE_PREFIX}${scopeKey}`;

export const cleanDismissedModals = (
  raw: Record<string, unknown>,
): Record<string, number> => {
  const entries = Object.entries(raw)
    .filter(([id, version]) => isSafeIdentifier(id) && isFiniteNumber(version))
    .slice(-MAX_DISMISSED_MODALS);
  const cleaned = Object.create(null) as Record<string, number>;
  for (const [id, version] of entries) {
    cleaned[id] = version as number;
  }
  return cleaned;
};

export const loadDismissedModals = (scopeKey: string): Record<string, number> => {
  if (!scopeKey) return {};
  try {
    if (typeof localStorage === 'undefined') return {};
    const raw = localStorage.getItem(dismissedStorageKey(scopeKey));
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    return isRecord(parsed) ? cleanDismissedModals(parsed) : {};
  } catch {
    return {};
  }
};

export const persistDismissedModals = (
  scopeKey: string,
  dismissed: Record<string, number>,
) => {
  if (!scopeKey) return;
  try {
    if (typeof localStorage === 'undefined') return;
    localStorage.setItem(
      dismissedStorageKey(scopeKey),
      JSON.stringify(cleanDismissedModals(dismissed)),
    );
  } catch {
    // Storage can be unavailable in private mode or when quota is exhausted.
  }
};

export const isModalDismissed = (
  dismissed: Record<string, number>,
  modal: { id: string; version?: number | null },
): boolean => {
  const dismissedVersion = dismissed[modal.id];
  if (!isFiniteNumber(dismissedVersion)) return false;
  const modalVersion = isFiniteNumber(modal.version) ? modal.version : 0;
  return dismissedVersion >= modalVersion;
};

export const getHttpStatus = (error: unknown): number | null => {
  if (!isRecord(error)) return null;
  if (isRecord(error.response) && isFiniteNumber(error.response.status)) {
    return error.response.status;
  }
  if (isFiniteNumber(error.status)) {
    return error.status;
  }
  return null;
};
