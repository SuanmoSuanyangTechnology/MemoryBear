import { create } from 'zustand';
import {
  getNotifications,
  notificationBannerClose,
  notificationRead,
  notificationReadAll,
} from '@/api/notification';
import {
  acquireNotificationRealtimeHost,
  configureNotificationRealtime,
  releaseNotificationRealtimeHost,
  requestNotificationSync,
  scheduleDegradedCountResync,
  setupNotificationRealtime,
  teardownNotificationRealtime,
  updateNotificationRealtimeCursor,
} from './notification/realtime';
import type {
  BannerMessage,
  FetchMessagesOptions,
  MarkAllReadResult,
  MarkModalsReadResult,
  ModalMessage,
  NotificationMessage,
  NotificationMessageTab,
  NotificationMessagesFilter,
  NotificationState,
  NotificationSyncPayload,
} from './notification/types';
import {
  cleanDismissedModals,
  emptyPagination,
  emptyStats,
  extractPaginatedMessages,
  getHttpStatus,
  getMessageCategory,
  isModalDismissed,
  isNotificationSyncPayload,
  loadDismissedModals,
  NOTIFICATION_PAGE_SIZE,
  normalizeStats,
  persistDismissedModals,
} from './notification/utils';

export type * from './notification/types';
export {
  buildNotificationScopeKey,
  getHttpStatus,
  getMessageCategory,
  isAlertUnresolved,
  isMessagePinned,
  NOTIFICATION_PAGE_SIZE,
} from './notification/utils';

let fetchSeq = 0;

export const useNotification = create<NotificationState>((set, get) => {
  configureNotificationRealtime({
    applySync: (payload) => get().applyNotificationSync(payload),
    getSnapshot: () => {
      const state = get();
      return {
        cursor: state.cursor ?? '',
        changed: false,
        refresh_list: false,
        unread: state.notificationStats,
        banners: state.bannerMessages,
        modals: state.modalMessages,
      };
    },
  });

  const resetStoreState = (nextScopeKey = '') => {
    fetchSeq += 1;
    set((state) => ({
      scopeKey: nextScopeKey,
      scopeEpoch: state.scopeEpoch + 1,
      messages: [],
      notificationStats: emptyStats(),
      loading: false,
      error: null,
      errorStatus: null,
      bannerMessages: [],
      modalMessages: [],
      dismissedModals: loadDismissedModals(nextScopeKey),
      pagination: emptyPagination(),
      lastFilter: null,
      readSnapshot: null,
      cursor: null,
      syncRefreshTick: 0,
      markingAllRead: false,
    }));
  };

  return {
    scopeKey: '',
    scopeEpoch: 0,
    messages: [],
    notificationStats: emptyStats(),
    loading: false,
    error: null,
    errorStatus: null,
    bannerMessages: [],
    modalMessages: [],
    dismissedModals: {},
    pagination: emptyPagination(),
    lastFilter: null,
    readSnapshot: null,
    cursor: null,
    syncRefreshTick: 0,
    markingAllRead: false,

    setScope: (scopeKey: string) => {
      const current = get().scopeKey;
      if (current === scopeKey) {
        if (scopeKey) setupNotificationRealtime(scopeKey);
        return;
      }
      resetStoreState(scopeKey);
      if (scopeKey) {
        setupNotificationRealtime(scopeKey);
      } else {
        teardownNotificationRealtime();
      }
    },

    reset: () => {
      teardownNotificationRealtime();
      resetStoreState('');
    },

    fetchMessages: async (
      filter?: NotificationMessagesFilter,
      options?: FetchMessagesOptions,
    ): Promise<boolean> => {
      const effectiveFilter: NotificationMessagesFilter = filter
        ?? get().lastFilter
        ?? { tab: 'all' };
      const page = 1;
      const pageSize = NOTIFICATION_PAGE_SIZE;
      const reqSeq = ++fetchSeq;
      const expectedEpoch = get().scopeEpoch;
      const prevFilter = get().lastFilter;
      const filterChanged =
        !prevFilter
        || prevFilter.tab !== effectiveFilter.tab
        || prevFilter.is_read !== effectiveFilter.is_read;

      set((state) => ({
        loading: true,
        error: null,
        errorStatus: null,
        lastFilter: effectiveFilter,
        // Switching tab or read filter immediately invalidates any old read_snapshot
        ...(filterChanged ? { readSnapshot: null } : {}),
        pagination: {
          ...state.pagination,
          page,
          pageSize,
          loadingMore: false,
        },
      }));

      try {
        const response = await getNotifications({
          tab: effectiveFilter.tab,
          ...(effectiveFilter.is_read !== undefined ? { is_read: effectiveFilter.is_read } : {}),
          page,
          pagesize: pageSize,
        });

        if (reqSeq !== fetchSeq || expectedEpoch !== get().scopeEpoch) {
          return false;
        }

        const pageResult = extractPaginatedMessages(response, pageSize);

        set({
          messages: pageResult.messages,
          readSnapshot: pageResult.readSnapshot,
          error: null,
          errorStatus: null,
          pagination: {
            page: pageResult.page,
            pageSize: pageResult.pageSize,
            hasMore: pageResult.hasMore,
            loadingMore: false,
            total: pageResult.total,
            has_more: pageResult.has_more,
          },
        });
        return true;
      } catch (error) {
        if (reqSeq !== fetchSeq || expectedEpoch !== get().scopeEpoch) {
          return false;
        }
        const status = getHttpStatus(error);
        set((state) => ({
          error: error instanceof Error ? error.message : 'Failed to load notifications',
          errorStatus: status,
          // On 503 or explicit preserveOnError, retain previous page items and readSnapshot disabled if filter changed
          ...(options?.preserveOnError || status === 503 ? {} : { readSnapshot: null }),
          pagination: { ...state.pagination, loadingMore: false },
        }));
        return false;
      } finally {
        if (reqSeq === fetchSeq && expectedEpoch === get().scopeEpoch) {
          set({ loading: false });
        }
      }
    },

    loadMore: async () => {
      const { lastFilter, pagination, loading, scopeEpoch } = get();
      if (loading || pagination.loadingMore || !pagination.hasMore || !lastFilter) return;

      const nextPage = pagination.page + 1;
      const pageSize = pagination.pageSize || NOTIFICATION_PAGE_SIZE;
      const expectedSeq = fetchSeq;
      set({ pagination: { ...pagination, loadingMore: true } });

      try {
        const response = await getNotifications({
          tab: lastFilter.tab,
          ...(lastFilter.is_read !== undefined ? { is_read: lastFilter.is_read } : {}),
          page: nextPage,
          pagesize: pageSize,
        });

        if (expectedSeq !== fetchSeq || scopeEpoch !== get().scopeEpoch) {
          return;
        }

        const pageResult = extractPaginatedMessages(response, pageSize);

        set((state) => {
          const existingIds = new Set(state.messages.map((message) => message.id));
          const uniqueMessages = pageResult.messages.filter(
            (message) => !existingIds.has(message.id),
          );
          // Subsequent pages return read_snapshot=null; always keep first-page readSnapshot
          return {
            messages: [...state.messages, ...uniqueMessages],
            pagination: {
              ...state.pagination,
              page: nextPage,
              pageSize,
              total: pageResult.total,
              hasMore: pageResult.hasMore,
              has_more: pageResult.has_more || state.pagination.has_more,
              loadingMore: false,
            },
          };
        });
      } catch (error) {
        if (expectedSeq !== fetchSeq || scopeEpoch !== get().scopeEpoch) {
          return;
        }
        set((state) => ({
          error: error instanceof Error ? error.message : 'Failed to load notifications',
          errorStatus: getHttpStatus(error),
          pagination: { ...state.pagination, loadingMore: false },
        }));
      }
    },

    markItemReadLocally: (id: string, detail?: Partial<NotificationMessage>) => {
      set((state) => {
        const target = state.messages.find((item) => item.id === id);
        const wasUnread = target ? !target.is_read : false;
        const category = getMessageCategory(detail ?? target ?? {});

        const nextMessages = state.messages.map((item) => (
          item.id === id
            ? {
                ...item,
                ...detail,
                is_read: true,
              }
            : item
        ));

        let nextStats = state.notificationStats;
        if (wasUnread) {
          const nextNotification = category === 'notification'
            ? Math.max(0, state.notificationStats.notification - 1)
            : state.notificationStats.notification;
          const nextAlert = category === 'alert'
            ? Math.max(0, state.notificationStats.alert - 1)
            : state.notificationStats.alert;
          nextStats = {
            ...state.notificationStats,
            notification: nextNotification,
            alert: nextAlert,
            total: Math.max(0, nextNotification + nextAlert),
          };
        }

        return {
          messages: nextMessages,
          notificationStats: nextStats,
        };
      });
    },

    markAllAsRead: async (tab: NotificationMessageTab): Promise<MarkAllReadResult> => {
      const { readSnapshot, markingAllRead, scopeEpoch, lastFilter } = get();
      if (!readSnapshot || markingAllRead) {
        return { ok: false, marked: 0 };
      }

      set({ markingAllRead: true });
      try {
        const res = await notificationReadAll({
          tab,
          read_snapshot: readSnapshot,
        });

        if (scopeEpoch !== get().scopeEpoch) {
          return { ok: false, marked: 0 };
        }

        const marked = typeof res?.marked === 'number' && Number.isFinite(res.marked)
          ? res.marked
          : 0;
        const normalizedUnread = res?.unread !== undefined && res?.unread !== null
          ? normalizeStats(res.unread)
          : null;

        if (normalizedUnread) {
          // Per API spec: apply returned unread counts, keep last sync cursor for incremental /sync
          set({ notificationStats: normalizedUnread });
        } else if (res?.unread === null) {
          // Explicit null unread: keep old counts & cursor, schedule cursorless resync later
          scheduleDegradedCountResync();
        }

        // Refresh list preserving current tab & unreadOnly filter
        await get().fetchMessages(lastFilter ?? { tab }, { preserveOnError: true });
        return { ok: true, marked };
      } catch (error) {
        if (scopeEpoch !== get().scopeEpoch) {
          return { ok: false, marked: 0 };
        }
        const status = getHttpStatus(error);
        if (status === 409) {
          // Snapshot expired or mismatched: clear snapshot and reload list so user can re-trigger manually
          set({ readSnapshot: null });
          await get().fetchMessages(lastFilter ?? { tab }, { preserveOnError: true });
          return { ok: false, marked: 0, status: 409, staleSnapshot: true };
        }
        return { ok: false, marked: 0, status };
      } finally {
        if (scopeEpoch === get().scopeEpoch) {
          set({ markingAllRead: false });
        }
      }
    },

    closeBanner: async (id: string) => {
      const expectedEpoch = get().scopeEpoch;
      set((state) => ({
        bannerMessages: state.bannerMessages.filter((item) => item.id !== id),
      }));
      try {
        await notificationBannerClose(id);
      } catch {
        // Restore authoritative server state if close failed
        if (expectedEpoch === get().scopeEpoch) {
          void requestNotificationSync(false, { force: true });
        }
      }
    },

    dismissModals: (modalsToDismiss) => {
      if (!modalsToDismiss.length) return;
      const { scopeKey, dismissedModals } = get();
      const nextDismissed = { ...dismissedModals };
      const dismissedIds = new Set<string>();
      for (const item of modalsToDismiss) {
        nextDismissed[item.id] = item.version;
        dismissedIds.add(item.id);
      }
      const cleaned = cleanDismissedModals(nextDismissed);
      persistDismissedModals(scopeKey, cleaned);
      set((state) => ({
        dismissedModals: cleaned,
        modalMessages: state.modalMessages.filter((m) => !dismissedIds.has(m.id)),
      }));
    },

    markModalsRead: async (modalsToRead): Promise<MarkModalsReadResult> => {
      if (!modalsToRead.length) return { marked: 0, failed: 0 };
      const expectedEpoch = get().scopeEpoch;
      const settled = await Promise.allSettled(
        modalsToRead.map((item) => notificationRead(item.id)),
      );

      if (expectedEpoch !== get().scopeEpoch) {
        return { marked: 0, failed: 0 };
      }

      const succeeded: Array<{ id: string; version: number }> = [];
      let failed = 0;
      settled.forEach((result, idx) => {
        if (result.status === 'fulfilled') {
          succeeded.push(modalsToRead[idx]);
        } else {
          failed += 1;
        }
      });

      if (succeeded.length > 0) {
        get().dismissModals(succeeded);
        // Trigger immediate cursorless sync so bell badge & open list stay accurate
        void requestNotificationSync(false, { force: true });
      }

      return { marked: succeeded.length, failed };
    },

    syncNow: async (useCursor = false) => {
      await requestNotificationSync(useCursor, { force: true });
    },

    applyNotificationSync: (payload: NotificationSyncPayload) => {
      if (!isNotificationSyncPayload(payload)) return;
      const state = get();

      const nextStats = payload.unread !== undefined && payload.unread !== null
        ? normalizeStats(payload.unread)
        : null;

      // Adopt new cursor ONLY when server returned a valid unread stats object
      const nextCursor = nextStats && payload.cursor ? payload.cursor : state.cursor;
      if (nextStats && payload.cursor) {
        updateNotificationRealtimeCursor(payload.cursor);
      }

      // Per API spec: banners/modals omitted => preserve existing; [] => clear
      let nextBanners: BannerMessage[] | undefined;
      if (Array.isArray(payload.banners)) {
        nextBanners = payload.banners;
      }

      let nextModals: ModalMessage[] | undefined;
      if (Array.isArray(payload.modals)) {
        nextModals = payload.modals.filter(
          (modal) => !isModalDismissed(state.dismissedModals, modal),
        );
      }

      const shouldTickRefresh = Boolean(payload.refresh_list);

      set({
        cursor: nextCursor,
        ...(nextStats ? { notificationStats: nextStats } : {}),
        ...(nextBanners !== undefined ? { bannerMessages: nextBanners } : {}),
        ...(nextModals !== undefined ? { modalMessages: nextModals } : {}),
        ...(shouldTickRefresh ? { syncRefreshTick: state.syncRefreshTick + 1 } : {}),
      });
    },

    acquireRealtimeHost: acquireNotificationRealtimeHost,
    releaseRealtimeHost: releaseNotificationRealtimeHost,
    setupRealtime: setupNotificationRealtime,
    teardownRealtime: teardownNotificationRealtime,
  };
});
