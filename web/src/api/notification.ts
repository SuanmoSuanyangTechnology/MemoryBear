import type { AxiosRequestConfig } from 'axios';
import { request } from '@/utils/request';
import { handleSSE, type SSEMessage } from '@/utils/stream';
import type {
  NotificationDetail,
  NotificationMessageTab,
  NotificationReadAllResponse,
  NotificationSyncPayload,
} from '@/store/notification/types';

// Notification list
export const getNotificationListUrl = '/notifications';
export const getNotifications = (
  data?: {
    tab?: NotificationMessageTab;
    is_read?: boolean;
    page?: number;
    pagesize?: number;
  },
  config?: AxiosRequestConfig,
) => {
  return request.get(getNotificationListUrl, data, config);
};

// Notification details (backend auto-marks as read)
export const getNotificationDetail = (
  notification_id: string,
  config?: AxiosRequestConfig,
) => {
  return request.get<NotificationDetail>(`/notifications/${notification_id}`, undefined, config);
};

// Mark a single notification as read (used by announcement modal "标为已读" / "一键已读")
export const notificationRead = (notification_id: string) => {
  return request.post(`/notifications/${notification_id}/read`);
};

// Batch mark all as read by current tab + first-page read_snapshot
export const notificationReadAll = (data: {
  tab: NotificationMessageTab;
  read_snapshot: string;
}) => {
  return request.post<NotificationReadAllResponse>('/notifications/read-all', data);
};

// Close banner (does not change read status)
export const notificationBannerClose = (banner_id: string) => {
  return request.post(`/notifications/banners/${banner_id}/close`);
};

// Synchronize notification state /sync
export const notificationSync = (cursor?: string | null) => {
  const params = cursor ? { cursor } : undefined;
  return request.get<NotificationSyncPayload>('/notifications/sync', params);
};

// SSE real-time events
export const notificationsEvents = (
  onMessage?: (data: SSEMessage[]) => void,
  onAbort?: (abort: () => void) => void,
  onOpen?: () => void,
) => {
  return handleSSE(
    '/notifications/events',
    undefined,
    onMessage,
    {
      method: 'GET',
      onOpen,
      includeComments: true,
      headers: {
        Accept: 'text/event-stream',
      },
    },
    onAbort,
  );
};
