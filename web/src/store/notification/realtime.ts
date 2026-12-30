import { notificationsEvents, notificationSync } from '@/api/notification';
import type { SSEMessage } from '@/utils/stream';
import type { NotificationSyncPayload } from './types';
import { isNotificationSyncPayload, isRecord, normalizeStats } from './utils';
import { createSSESyncScheduler } from './sseSyncScheduler';

interface RealtimeBridge {
  applySync: (payload: NotificationSyncPayload) => void;
  getSnapshot: () => NotificationSyncPayload;
}

type NotificationBroadcastMessage =
  | {
      type: 'sync';
      scopeKey: string;
      payload: NotificationSyncPayload;
      targetTabId?: string;
    }
  | {
      type: 'state.request';
      scopeKey: string;
      senderTabId: string;
    };

const BROADCAST_CHANNEL_NAME = 'memorybear:notifications:sync';
const SSE_LEADER_LOCK_PREFIX = 'memorybear:notifications:sse-leader:';
const MAX_CHANNEL_ID_LENGTH = 256;

/** Delay before reconnecting after a graceful `server.shutdown` event. */
const SSE_RECONNECT_DELAY_MS = 30_000;
/** Interval for the notification sync polling fallback (SSE disconnected). */
const SYNC_POLL_INTERVAL_MS = 30_000;
/** Window used to coalesce bursts of SSE events into one sync request. */
const SSE_SYNC_BATCH_WINDOW_MS = 1_500;
/** Delay before cursorless recovery sync when server returns degraded unread=null. */
const DEGRADED_COUNT_RESYNC_DELAY_MS = 5_000;
/** Minimum gap between foreground visibilitychange syncs. */
const VISIBILITY_SYNC_THROTTLE_MS = 3_000;
/**
 * SSE heartbeat watchdog window.
 *
 * The server emits a comment line (`: heartbeat`) roughly every 60s.
 * If nothing has been received for ~2.5x that window the stream is treated as
 * silently dead (half-open TCP / stuck proxy) and forcefully reconnected.
 */
const SSE_HEARTBEAT_WATCHDOG_MS = 150_000;
/** Reconnect delay when the heartbeat watchdog fires. */
const SSE_HEARTBEAT_RECONNECT_DELAY_MS = 2_000;
/**
 * Grace period before tearing down SSE after the last layout host unmounts.
 * Keeps the SSE connection alive across transient layout switches
 * (e.g. AuthLayout -> AuthSpaceLayout or route-guard Spin flicker) for the
 * same account, while explicit logout / scope changes tear down immediately.
 */
const HOST_TEARDOWN_GRACE_MS = 600;

const TAB_ID = typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
  ? crypto.randomUUID()
  : `${Date.now()}-${Math.random().toString(36).slice(2)}`;

interface PendingSyncRequest {
  useCursor: boolean;
}

type FailureReason = 'server.shutdown' | 'heartbeat.timeout';
type CommentName = 'heartbeat' | 'connected';

let bridge: RealtimeBridge | null = null;
let channel: BroadcastChannel | null = null;
let sseAbort: (() => void) | null = null;
let sseStarted = false;
let sseConnected = false;
let realtimeEnabled = false;
let activeScopeKey = '';
let scopeEpoch = 0;
let isSSELeader = false;
let activeLeaderEpoch: number | null = null;
let leaderElectionStarted = false;
let leaderElectionController: AbortController | null = null;
let releaseSSELeadership: (() => void) | null = null;
let hostMountCount = 0;
let deferredTeardownTimer: ReturnType<typeof setTimeout> | null = null;
let sseConnectionId = 0;
let sseReconnectTimer: ReturnType<typeof setTimeout> | null = null;
let syncPollTimer: ReturnType<typeof setInterval> | null = null;
let degradedResyncTimer: ReturnType<typeof setTimeout> | null = null;
let syncCursor: string | null = null;
let syncInFlight: Promise<void> | null = null;
let pendingSyncRequest: PendingSyncRequest | null = null;
let syncRetryBlockedUntil = 0;
let heartbeatWatchdogTimer: ReturnType<typeof setTimeout> | null = null;
let lastVisibilitySyncAt = 0;
let visibilityListenerAttached = false;

/* -------------------------------------------------------------------------- */
/*                               Type predicates                              */
/* -------------------------------------------------------------------------- */

const isChannelId = (value: unknown): value is string =>
  typeof value === 'string'
  && value.length > 0
  && value.length <= MAX_CHANNEL_ID_LENGTH;

const isActiveConnection = (connectionId: number, epoch: number): boolean =>
  realtimeEnabled && isSSELeader && connectionId === sseConnectionId && epoch === scopeEpoch;

const parseBroadcastMessage = (value: unknown): NotificationBroadcastMessage | null => {
  if (!isRecord(value)) return null;
  if (typeof value.scopeKey !== 'string' || !value.scopeKey) return null;

  if (value.type === 'state.request' && isChannelId(value.senderTabId)) {
    return {
      type: 'state.request',
      scopeKey: value.scopeKey,
      senderTabId: value.senderTabId,
    };
  }

  if (
    value.type === 'sync'
    && isNotificationSyncPayload(value.payload)
    && (value.targetTabId === undefined || isChannelId(value.targetTabId))
  ) {
    return {
      type: 'sync',
      scopeKey: value.scopeKey,
      payload: value.payload,
      targetTabId: value.targetTabId,
    };
  }

  return null;
};

const hasComment = (messages: SSEMessage[], name: CommentName): boolean =>
  messages.some((message) => message.comment === name);

/* -------------------------------------------------------------------------- */
/*                          BroadcastChannel helpers                          */
/* -------------------------------------------------------------------------- */

const getBroadcastChannel = () => {
  if (typeof BroadcastChannel === 'undefined') return null;
  if (!channel) {
    try {
      channel = new BroadcastChannel(BROADCAST_CHANNEL_NAME);
    } catch {
      channel = null;
    }
  }
  return channel;
};

const closeBroadcastChannel = () => {
  if (!channel) return;
  try { channel.close(); } catch { /* noop */ }
  channel = null;
};

const broadcastSyncPayload = (
  payload: NotificationSyncPayload,
  targetTabId?: string,
) => {
  if (!activeScopeKey) return;
  const activeChannel = getBroadcastChannel();
  if (!activeChannel) return;
  try {
    activeChannel.postMessage({
      type: 'sync',
      scopeKey: activeScopeKey,
      payload,
      targetTabId,
    });
  } catch { /* noop */ }
};

/* -------------------------------------------------------------------------- */
/*                          SSE event-data extraction                         */
/* -------------------------------------------------------------------------- */

const parseEventData = (value: unknown): unknown => {
  if (typeof value !== 'string') return value;
  try {
    return JSON.parse(value);
  } catch {
    return value;
  }
};

const extractEventPayload = (data: SSEMessage['data']): Record<string, unknown> | null => {
  let current: unknown = parseEventData(data);
  if (!isRecord(current)) return null;
  if (isRecord(current.data)) return current.data;
  return current;
};

/* -------------------------------------------------------------------------- */
/*                          notificationSync orchestration                    */
/* -------------------------------------------------------------------------- */

const clearDegradedResyncTimer = () => {
  if (!degradedResyncTimer) return;
  clearTimeout(degradedResyncTimer);
  degradedResyncTimer = null;
};

export const scheduleDegradedCountResync = () => {
  if (!realtimeEnabled || degradedResyncTimer) return;
  const expectedEpoch = scopeEpoch;
  degradedResyncTimer = setTimeout(() => {
    degradedResyncTimer = null;
    if (!realtimeEnabled || expectedEpoch !== scopeEpoch) return;
    void requestNotificationSync(false);
  }, DEGRADED_COUNT_RESYNC_DELAY_MS);
};

const isNotificationSyncRetryBlocked = () => Date.now() < syncRetryBlockedUntil;

export const performNotificationSync = async (
  useCursor: boolean,
): Promise<boolean> => {
  const expectedEpoch = scopeEpoch;
  if (!activeScopeKey) return false;

  try {
    const queryCursor = useCursor ? syncCursor : null;
    const response: unknown = await notificationSync(queryCursor);
    if (expectedEpoch !== scopeEpoch) return false;

    if (!isNotificationSyncPayload(response)) {
      syncRetryBlockedUntil = Date.now() + SYNC_POLL_INTERVAL_MS;
      return false;
    }

    // Per API contract: adopt new cursor ONLY when unread stats object is returned.
    // When changed=true && unread=null, preserve old count & old cursor and schedule cursorless resync.
    const hasValidUnread = response.unread !== undefined && response.unread !== null && Boolean(normalizeStats(response.unread));
    if (hasValidUnread && response.cursor) {
      syncCursor = response.cursor;
      clearDegradedResyncTimer();
    } else if (response.changed && response.unread === null) {
      scheduleDegradedCountResync();
    }

    bridge?.applySync(response);
    broadcastSyncPayload(response);
    syncRetryBlockedUntil = 0;
    return true;
  } catch {
    if (expectedEpoch === scopeEpoch) {
      syncRetryBlockedUntil = Date.now() + SYNC_POLL_INTERVAL_MS;
    }
    return false;
  }
};

export const requestNotificationSync = (
  useCursor = false,
  options?: { force?: boolean },
) => {
  if (!activeScopeKey) return Promise.resolve();

  if (!options?.force && useCursor && isNotificationSyncRetryBlocked()) {
    return syncInFlight ?? Promise.resolve();
  }

  if (syncInFlight) {
    if (!pendingSyncRequest) {
      pendingSyncRequest = { useCursor };
    } else if (!useCursor) {
      // Upgrade pending incremental sync to full cursorless sync
      pendingSyncRequest = { useCursor: false };
    }
    return syncInFlight;
  }

  const expectedEpoch = scopeEpoch;
  syncInFlight = (async () => {
    let req: PendingSyncRequest | null = { useCursor };
    while (req && expectedEpoch === scopeEpoch) {
      const ok = await performNotificationSync(req.useCursor);
      if (!ok || expectedEpoch !== scopeEpoch) {
        pendingSyncRequest = null;
        break;
      }
      req = pendingSyncRequest;
      pendingSyncRequest = null;
    }
  })().finally(() => {
    syncInFlight = null;
  });

  return syncInFlight;
};

const sseSyncScheduler = createSSESyncScheduler(
  SSE_SYNC_BATCH_WINDOW_MS,
  (useCursor) => {
    if (!realtimeEnabled || !isSSELeader) return;
    if (useCursor && isNotificationSyncRetryBlocked()) return;
    void requestNotificationSync(useCursor);
  },
);

const LEGACY_SYNC_EVENTS = new Set([
  'sync',
  'unread.changed',
  'banner.changed',
  'notification.published',
  'notification.withdrawn',
  'notification.expired',
]);

const handleSSEMessages = (
  items: SSEMessage[],
  connectionId: number,
  epoch: number,
): number | null => {
  let retryAfterMs: number | null = null;

  for (const message of items) {
    if (message.event === 'error') {
      const payload = extractEventPayload(message.data);
      const retrySec = payload && typeof payload.retry_after_seconds === 'number'
        ? payload.retry_after_seconds
        : null;
      if (retrySec && retrySec > 0) {
        retryAfterMs = retrySec * 1_000;
      }
      continue;
    }

    if (message.event === 'server.shutdown') {
      handleServerShutdown(connectionId, epoch, 'server.shutdown');
      continue;
    }

    if (message.event === 'notification.sync') {
      const payload = extractEventPayload(message.data);
      if (payload?.reason === 'connected') {
        // Initial SSE connected event -> immediate cursorless calibration
        markSSEConnected(connectionId, epoch);
        void requestNotificationSync(false, { force: true });
      } else {
        // Business event coalesced as notification.sync -> incremental sync with cursor
        if (!isNotificationSyncRetryBlocked()) {
          sseSyncScheduler.schedule(true);
        }
      }
      continue;
    }

    if (message.event && LEGACY_SYNC_EVENTS.has(message.event)) {
      if (!isNotificationSyncRetryBlocked()) {
        sseSyncScheduler.schedule(true);
      }
    }
  }

  return retryAfterMs;
};

/* -------------------------------------------------------------------------- */
/*                          Timer / poll lifecycle                            */
/* -------------------------------------------------------------------------- */

const clearSSEReconnectTimer = () => {
  if (!sseReconnectTimer) return;
  clearTimeout(sseReconnectTimer);
  sseReconnectTimer = null;
};

const stopNotificationSyncPolling = () => {
  if (!syncPollTimer) return;
  clearInterval(syncPollTimer);
  syncPollTimer = null;
};

const pollWhileSSEDisconnected = () => {
  if (!realtimeEnabled || !isSSELeader || sseConnected) return;
  void requestNotificationSync(false);
};

const startNotificationSyncPolling = () => {
  if (!realtimeEnabled || !isSSELeader || sseConnected || syncPollTimer) return;
  pollWhileSSEDisconnected();
  syncPollTimer = setInterval(pollWhileSSEDisconnected, SYNC_POLL_INTERVAL_MS);
};

const clearHeartbeatWatchdog = () => {
  if (!heartbeatWatchdogTimer) return;
  clearTimeout(heartbeatWatchdogTimer);
  heartbeatWatchdogTimer = null;
};

const kickHeartbeatWatchdog = (connectionId: number, epoch: number) => {
  clearHeartbeatWatchdog();
  heartbeatWatchdogTimer = setTimeout(() => {
    heartbeatWatchdogTimer = null;
    if (isActiveConnection(connectionId, epoch) && sseConnected) {
      handleServerShutdown(connectionId, epoch, 'heartbeat.timeout');
    }
  }, SSE_HEARTBEAT_WATCHDOG_MS);
};

/* -------------------------------------------------------------------------- */
/*                          Foreground visibility sync                        */
/* -------------------------------------------------------------------------- */

const handleVisibilityChange = () => {
  if (typeof document === 'undefined' || document.visibilityState !== 'visible') return;
  if (!realtimeEnabled || !activeScopeKey) return;
  const now = Date.now();
  if (now - lastVisibilitySyncAt < VISIBILITY_SYNC_THROTTLE_MS) return;
  lastVisibilitySyncAt = now;
  // Returning to foreground -> cursorless calibration
  if (isSSELeader) {
    void requestNotificationSync(false, { force: true });
  } else {
    const activeChannel = getBroadcastChannel();
    activeChannel?.postMessage({
      type: 'state.request',
      scopeKey: activeScopeKey,
      senderTabId: TAB_ID,
    });
  }
};

const attachVisibilityListener = () => {
  if (typeof document === 'undefined' || visibilityListenerAttached) return;
  document.addEventListener('visibilitychange', handleVisibilityChange);
  visibilityListenerAttached = true;
};

const detachVisibilityListener = () => {
  if (typeof document === 'undefined' || !visibilityListenerAttached) return;
  document.removeEventListener('visibilitychange', handleVisibilityChange);
  visibilityListenerAttached = false;
};

/* -------------------------------------------------------------------------- */
/*                          SSE connection lifecycle                          */
/* -------------------------------------------------------------------------- */

const markSSEConnected = (connectionId: number, epoch: number) => {
  if (!isActiveConnection(connectionId, epoch)) return;
  if (!sseConnected) {
    sseConnected = true;
    stopNotificationSyncPolling();
  }
  kickHeartbeatWatchdog(connectionId, epoch);
};

const teardownSSERuntime = () => {
  sseConnected = false;
  sseConnectionId += 1;
  sseStarted = false;
  clearSSEReconnectTimer();
  clearHeartbeatWatchdog();
  sseSyncScheduler.clear();

  const abort = sseAbort;
  sseAbort = null;
  if (abort) {
    try { abort(); } catch { /* noop */ }
  }
};

const stopSSEConnection = () => {
  teardownSSERuntime();
  stopNotificationSyncPolling();
  clearDegradedResyncTimer();
};

const scheduleSSEReconnect = (delayMs: number = SSE_RECONNECT_DELAY_MS) => {
  clearSSEReconnectTimer();
  if (!realtimeEnabled || !isSSELeader) return;
  const expectedEpoch = scopeEpoch;

  sseReconnectTimer = setTimeout(() => {
    sseReconnectTimer = null;
    if (realtimeEnabled && isSSELeader && expectedEpoch === scopeEpoch) {
      startSSEConnection();
    }
  }, delayMs);
};

function handleServerShutdown(
  connectionId: number,
  epoch: number,
  reason: FailureReason = 'server.shutdown',
) {
  if (!isActiveConnection(connectionId, epoch)) return;

  teardownSSERuntime();
  startNotificationSyncPolling();

  if (reason === 'heartbeat.timeout') {
    scheduleSSEReconnect(SSE_HEARTBEAT_RECONNECT_DELAY_MS);
  } else {
    scheduleSSEReconnect();
  }
}

function startSSEConnection() {
  if (!realtimeEnabled || !isSSELeader || sseStarted || sseAbort || !activeScopeKey) return;

  clearSSEReconnectTimer();
  const connectionId = ++sseConnectionId;
  const epoch = scopeEpoch;
  sseStarted = true;
  let customRetryDelayMs: number | null = null;

  void notificationsEvents(
    (messages) => {
      if (!isActiveConnection(connectionId, epoch)) return;
      const list = Array.isArray(messages) ? messages : [];

      const hasHeartbeat = hasComment(list, 'heartbeat');
      const hasConnected = hasComment(list, 'connected');
      const hasAnyActivity = hasHeartbeat || hasConnected || list.length > 0;

      if (hasAnyActivity) kickHeartbeatWatchdog(connectionId, epoch);
      if (hasHeartbeat || hasConnected) markSSEConnected(connectionId, epoch);

      const maybeRetryMs = handleSSEMessages(list, connectionId, epoch);
      if (maybeRetryMs !== null) {
        customRetryDelayMs = maybeRetryMs;
      }
    },
    (abort) => {
      if (isActiveConnection(connectionId, epoch)) {
        sseAbort = abort;
      } else {
        try { abort(); } catch { /* noop */ }
      }
    },
    () => {
      markSSEConnected(connectionId, epoch);
    },
  ).catch(() => undefined).finally(() => {
    if (connectionId !== sseConnectionId || epoch !== scopeEpoch) return;
    teardownSSERuntime();
    startNotificationSyncPolling();
    scheduleSSEReconnect(customRetryDelayMs ?? SSE_RECONNECT_DELAY_MS);
  });
}

/* -------------------------------------------------------------------------- */
/*                          Leader election (Web Locks)                       */
/* -------------------------------------------------------------------------- */

const becomeSSELeaderWithoutLock = (epoch: number) => {
  if (!realtimeEnabled || isSSELeader || epoch !== scopeEpoch) return;
  isSSELeader = true;
  activeLeaderEpoch = epoch;
  sseConnected = false;
  startNotificationSyncPolling();
  startSSEConnection();
};

const startSSELeaderElection = (epoch: number) => {
  if (!realtimeEnabled || isSSELeader || leaderElectionStarted || !activeScopeKey) return;
  if (epoch !== scopeEpoch) return;

  const lockManager = typeof navigator !== 'undefined' ? navigator.locks : undefined;
  if (!lockManager) {
    becomeSSELeaderWithoutLock(epoch);
    return;
  }

  leaderElectionStarted = true;
  const controller = new AbortController();
  leaderElectionController = controller;
  const lockName = `${SSE_LEADER_LOCK_PREFIX}${activeScopeKey}`;

  void lockManager.request(
    lockName,
    { mode: 'exclusive', signal: controller.signal },
    async () => {
      if (!realtimeEnabled || controller.signal.aborted || epoch !== scopeEpoch) return;

      isSSELeader = true;
      activeLeaderEpoch = epoch;
      sseConnected = false;
      let releaseLeadership: () => void = () => undefined;
      const leadershipLifetime = new Promise<void>((resolve) => {
        releaseLeadership = resolve;
      });
      releaseSSELeadership = releaseLeadership;

      startNotificationSyncPolling();
      startSSEConnection();

      try {
        await leadershipLifetime;
      } finally {
        if (releaseSSELeadership === releaseLeadership) releaseSSELeadership = null;
        if (activeLeaderEpoch === epoch) {
          activeLeaderEpoch = null;
          if (isSSELeader) {
            isSSELeader = false;
            stopSSEConnection();
          }
        }
      }
    },
  ).catch((error: unknown) => {
    if (
      realtimeEnabled
      && epoch === scopeEpoch
      && (!(error instanceof DOMException) || error.name !== 'AbortError')
    ) {
      becomeSSELeaderWithoutLock(epoch);
    }
  }).finally(() => {
    if (leaderElectionController === controller) {
      leaderElectionController = null;
      leaderElectionStarted = false;
    }
    // Even if scopeEpoch advanced while the previous Web Lock was releasing
    // asynchronously, kick off leader election for the latest scopeEpoch.
    if (realtimeEnabled && !isSSELeader && !leaderElectionStarted && activeScopeKey) {
      startSSELeaderElection(scopeEpoch);
    }
  });
};

/* -------------------------------------------------------------------------- */
/*                              Public API                                    */
/* -------------------------------------------------------------------------- */

export const configureNotificationRealtime = (nextBridge: RealtimeBridge) => {
  bridge = nextBridge;
};

export const updateNotificationRealtimeCursor = (cursor: string | null) => {
  syncCursor = cursor;
};

const clearDeferredTeardownTimer = () => {
  if (!deferredTeardownTimer) return;
  clearTimeout(deferredTeardownTimer);
  deferredTeardownTimer = null;
};

export const acquireNotificationRealtimeHost = () => {
  hostMountCount += 1;
  clearDeferredTeardownTimer();
};

export const releaseNotificationRealtimeHost = () => {
  hostMountCount = Math.max(0, hostMountCount - 1);
  if (hostMountCount > 0) return;

  clearDeferredTeardownTimer();
  deferredTeardownTimer = setTimeout(() => {
    deferredTeardownTimer = null;
    if (hostMountCount === 0) {
      teardownNotificationRealtime();
    }
  }, HOST_TEARDOWN_GRACE_MS);
};

export const setupNotificationRealtime = (scopeKey: string) => {
  clearDeferredTeardownTimer();

  if (!scopeKey) {
    teardownNotificationRealtime();
    return;
  }

  if (realtimeEnabled && activeScopeKey === scopeKey) {
    return;
  }

  // Tear down any previous scope first so cross-account state never leaks
  teardownNotificationRealtime();

  scopeEpoch += 1;
  activeScopeKey = scopeKey;
  syncCursor = null;
  syncRetryBlockedUntil = 0;
  pendingSyncRequest = null;
  realtimeEnabled = true;

  attachVisibilityListener();

  const activeChannel = getBroadcastChannel();
  if (activeChannel) {
    activeChannel.onmessage = (event: MessageEvent<unknown>) => {
      const message = parseBroadcastMessage(event.data);
      if (!message || message.scopeKey !== activeScopeKey) return;

      if (
        message.type === 'sync'
        && (!message.targetTabId || message.targetTabId === TAB_ID)
      ) {
        // Keep cursor in sync across follower tabs as well
        const hasValidUnread = message.payload.unread !== undefined
          && message.payload.unread !== null
          && Boolean(normalizeStats(message.payload.unread));
        if (hasValidUnread && message.payload.cursor) {
          syncCursor = message.payload.cursor;
        }
        bridge?.applySync(message.payload);
        return;
      }

      if (message.type === 'state.request' && isSSELeader) {
        const snapshot = bridge?.getSnapshot();
        if (snapshot && isNotificationSyncPayload(snapshot)) {
          broadcastSyncPayload(snapshot, message.senderTabId);
        }
      }
    };
    activeChannel.postMessage({
      type: 'state.request',
      scopeKey: activeScopeKey,
      senderTabId: TAB_ID,
    });
  }

  startSSELeaderElection(scopeEpoch);
};

export const teardownNotificationRealtime = () => {
  clearDeferredTeardownTimer();
  scopeEpoch += 1;
  realtimeEnabled = false;
  activeScopeKey = '';
  syncCursor = null;
  syncRetryBlockedUntil = 0;
  pendingSyncRequest = null;

  detachVisibilityListener();

  if (leaderElectionController) {
    try { leaderElectionController.abort(); } catch { /* noop */ }
  }

  const releaseLeadership = releaseSSELeadership;
  releaseSSELeadership = null;
  if (releaseLeadership) releaseLeadership();

  isSSELeader = false;
  activeLeaderEpoch = null;
  stopSSEConnection();
  closeBroadcastChannel();
};
