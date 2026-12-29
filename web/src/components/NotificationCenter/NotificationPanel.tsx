import { useCallback, useEffect, useRef, useState } from 'react';
import { App, Button, Checkbox, Divider, Flex, Space, Spin } from 'antd';
import { ArrowLeftOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import clsx from 'clsx';
import InfiniteScroll from 'react-infinite-scroll-component';

import {
  getHttpStatus,
  getMessageCategory,
  isAlertUnresolved,
  isMessagePinned,
  useNotification,
  type AlertSeverity,
  type NotificationDetail,
  type NotificationMessage,
  type NotificationMessageTab,
} from '@/store/notification';
import { getNotificationDetail } from '@/api/notification';
import { usePermission } from '@/hooks/usePermission';
import { useUser } from '@/store/user';
import { formatDateTime } from '@/utils/format';
import Empty from '@/components/Empty';
import RbMarkdown from '@/components/Markdown';
import Tag, { type TagProps } from '@/components/Tag';
import styles from './index.module.css';

const severityColors: Record<AlertSeverity, TagProps['color']> = {
  P0: 'error',
  P1: 'error',
  P2: 'warning',
  P3: 'processing',
};

interface NotificationPanelProps {
  open: boolean;
  onClose?: () => void;
}

type DetailState =
  | { status: 'idle' }
  | { status: 'loading'; preview: NotificationMessage }
  | { status: 'loaded'; detail: NotificationDetail }
  | { status: 'invalid'; preview: NotificationMessage }
  | { status: 'error'; preview: NotificationMessage };

const NOTIFICATION_SCROLL_ID = 'notification-list-scroll';

const NotificationPanel = ({ open, onClose }: NotificationPanelProps) => {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const navigate = useNavigate();
  const { hasMenu } = usePermission();
  const { user } = useUser();

  const {
    messages,
    loading,
    error,
    notificationStats,
    pagination,
    readSnapshot,
    syncRefreshTick,
    markingAllRead,
    scopeEpoch,
    fetchMessages,
    loadMore,
    markItemReadLocally,
    markAllAsRead,
  } = useNotification();

  const [tab, setTab] = useState<NotificationMessageTab>('all');
  const [unreadOnly, setUnreadOnly] = useState(false);
  const [detailState, setDetailState] = useState<DetailState>({ status: 'idle' });
  const [hasNewMessagesTip, setHasNewMessagesTip] = useState(false);
  const [highlightedId, setHighlightedId] = useState<string | null>(null);

  const listRef = useRef<HTMLDivElement | null>(null);
  const savedScrollTopRef = useRef(0);
  const prevOpenRef = useRef(false);
  const prevRefreshTickRef = useRef(syncRefreshTick);
  const detailReqSeqRef = useRef(0);
  const pendingScrollUnresolvedRef = useRef(false);
  const highlightTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const isDetailView = detailState.status !== 'idle';

  const buildFilter = useCallback(
    (nextTab: NotificationMessageTab, nextUnreadOnly: boolean) => ({
      tab: nextTab,
      ...(nextUnreadOnly ? { is_read: false } : {}),
    }),
    [],
  );

  // Reset to default tab='all' & unreadOnly=false each time the bell popover opens (PRD §12.1)
  useEffect(() => {
    const wasOpen = prevOpenRef.current;
    prevOpenRef.current = open;
    if (open && !wasOpen) {
      detailReqSeqRef.current += 1;
      savedScrollTopRef.current = 0;
      prevRefreshTickRef.current = syncRefreshTick;
      setTab('all');
      setUnreadOnly(false);
      setDetailState({ status: 'idle' });
      setHasNewMessagesTip(false);
      setHighlightedId(null);
      void fetchMessages({ tab: 'all' });
    }
  }, [open, fetchMessages, syncRefreshTick]);

  // Clear detail view if account/tenant scope changes
  useEffect(() => {
    detailReqSeqRef.current += 1;
    setDetailState({ status: 'idle' });
    setHasNewMessagesTip(false);
  }, [scopeEpoch]);

  // Cleanup highlight timer on unmount
  useEffect(() => {
    return () => {
      if (highlightTimerRef.current) clearTimeout(highlightTimerRef.current);
    };
  }, []);

  // Respond to /sync refresh_list=true while panel is open without interrupting history reading or detail view
  useEffect(() => {
    if (!open) {
      prevRefreshTickRef.current = syncRefreshTick;
      return;
    }
    if (syncRefreshTick === prevRefreshTickRef.current) return;
    prevRefreshTickRef.current = syncRefreshTick;

    const scrollTop = listRef.current?.scrollTop ?? 0;
    if (isDetailView || scrollTop > 40) {
      setHasNewMessagesTip(true);
    } else {
      void fetchMessages(buildFilter(tab, unreadOnly), { preserveOnError: true });
    }
  }, [open, syncRefreshTick, isDetailView, tab, unreadOnly, fetchMessages, buildFilter]);

  // Scroll to first unresolved alert after jumping from the "未恢复告警 M 条" pill
  useEffect(() => {
    if (!pendingScrollUnresolvedRef.current || loading || tab !== 'alert' || unreadOnly) return;
    pendingScrollUnresolvedRef.current = false;

    const firstUnresolved = messages.find((item) => isAlertUnresolved(item));
    if (!firstUnresolved) return;

    requestAnimationFrame(() => {
      const container = listRef.current;
      const target = container?.querySelector<HTMLElement>(
        `[data-notification-id="${CSS.escape(firstUnresolved.id)}"]`,
      );
      target?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      setHighlightedId(firstUnresolved.id);
      if (highlightTimerRef.current) clearTimeout(highlightTimerRef.current);
      highlightTimerRef.current = setTimeout(() => {
        setHighlightedId(null);
      }, 2_200);
    });
  }, [loading, tab, unreadOnly, messages]);

  const handleTabChange = (nextTab: NotificationMessageTab) => {
    if (nextTab === tab) return;
    savedScrollTopRef.current = 0;
    setTab(nextTab);
    setHasNewMessagesTip(false);
    setHighlightedId(null);
    if (listRef.current) listRef.current.scrollTop = 0;
    void fetchMessages(buildFilter(nextTab, unreadOnly), { preserveOnError: true });
  };

  const handleUnreadOnlyChange = (checked: boolean) => {
    savedScrollTopRef.current = 0;
    setUnreadOnly(checked);
    setHasNewMessagesTip(false);
    if (listRef.current) listRef.current.scrollTop = 0;
    void fetchMessages(buildFilter(tab, checked), { preserveOnError: true });
  };

  const handleJumpUnresolvedAlerts = () => {
    pendingScrollUnresolvedRef.current = true;
    setHasNewMessagesTip(false);
    setDetailState({ status: 'idle' });
    if (tab !== 'alert' || unreadOnly) {
      setTab('alert');
      setUnreadOnly(false);
      void fetchMessages({ tab: 'alert' }, { preserveOnError: true });
    } else {
      // Already on alert tab without unread filter: reload & scroll to first unresolved
      void fetchMessages({ tab: 'alert' }, { preserveOnError: true });
    }
  };

  const handleClickNewMessagesTip = () => {
    setHasNewMessagesTip(false);
    savedScrollTopRef.current = 0;
    if (listRef.current) listRef.current.scrollTop = 0;
    void fetchMessages(buildFilter(tab, unreadOnly), { preserveOnError: true });
  };

  const handleNext = () => {
    if (loading || pagination.loadingMore || !pagination.hasMore) return;
    void loadMore();
  };

  const loadDetail = useCallback(
    async (item: NotificationMessage) => {
      const reqSeq = ++detailReqSeqRef.current;
      const expectedEpoch = useNotification.getState().scopeEpoch;
      setDetailState({ status: 'loading', preview: item });

      try {
        const res = await getNotificationDetail(item.id);
        if (
          reqSeq !== detailReqSeqRef.current
          || expectedEpoch !== useNotification.getState().scopeEpoch
        ) {
          return;
        }
        const detail = res as NotificationDetail;
        setDetailState({ status: 'loaded', detail });
        // Backend auto-marks as read only when detail succeeds
        markItemReadLocally(item.id, detail);
      } catch (err) {
        if (
          reqSeq !== detailReqSeqRef.current
          || expectedEpoch !== useNotification.getState().scopeEpoch
        ) {
          return;
        }
        const status = getHttpStatus(err);
        if (status === 404 || status === 409) {
          setDetailState({ status: 'invalid', preview: item });
          // Per API spec: refresh current list on 404/409, do NOT auto-read replacement
          void fetchMessages(buildFilter(tab, unreadOnly), { preserveOnError: true });
        } else {
          // Retain unread state on failure; allow manual retry
          setDetailState({ status: 'error', preview: item });
        }
      }
    },
    [markItemReadLocally, fetchMessages, buildFilter, tab, unreadOnly],
  );

  const handleOpenDetail = (item: NotificationMessage) => {
    savedScrollTopRef.current = listRef.current?.scrollTop ?? 0;
    void loadDetail(item);
  };

  const handleBackToList = () => {
    detailReqSeqRef.current += 1;
    setDetailState({ status: 'idle' });
    // Restore previous scroll position when returning to list (PRD §12.1)
    requestAnimationFrame(() => {
      if (listRef.current) {
        listRef.current.scrollTop = savedScrollTopRef.current;
      }
    });
  };

  const tabUnreadCount =
    tab === 'all'
      ? notificationStats.total
      : tab === 'notification'
        ? notificationStats.notification
        : notificationStats.alert;

  const markAllLabelBase =
    tab === 'all'
      ? t('notificationCenter.actions.markAllReadAll')
      : tab === 'notification'
        ? t('notificationCenter.actions.markAllReadNotification')
        : t('notificationCenter.actions.markAllReadAlert');

  const markAllLabel = tabUnreadCount > 0
    ? `${markAllLabelBase}（${tabUnreadCount}）`
    : markAllLabelBase;

  const markAllDisabled = tabUnreadCount === 0 || !readSnapshot || markingAllRead;

  const handleMarkAllRead = async () => {
    if (markAllDisabled) return;
    const result = await markAllAsRead(tab);
    if (result.ok) {
      message.success(t('notificationCenter.messages.markedReadCount', { count: result.marked }));
    } else if (result.staleSnapshot) {
      message.warning(t('notificationCenter.messages.snapshotExpired'));
    } else {
      message.error(t('notificationCenter.messages.markReadFailed'));
    }
  };

  const resolveBusinessEntry = (detail: NotificationDetail): { label: string; path: string } | null => {
    if (getMessageCategory(detail) !== 'alert') return null;
    const metric = detail.alert_metric;
    if (metric === 'enterprise_balance' || metric === 'quota_usage') {
      if (hasMenu('business.pricing')) {
        return { label: t('notificationCenter.actions.viewUsage'), path: '/pricing' };
      }
      return null;
    }
    if (metric === 'api_key_expiry') {
      const sameWorkspace = !detail.workspace_id || detail.workspace_id === user?.current_workspace_id;
      if (sameWorkspace && hasMenu('tenant.settings_keys')) {
        return { label: t('notificationCenter.actions.viewApiKeys'), path: '/api-key' };
      }
      return null;
    }
    if (metric === 'model_gateway_health') {
      if (hasMenu('tenant.models')) {
        return { label: t('notificationCenter.actions.viewModels'), path: '/model' };
      }
      return null;
    }
    return null;
  };

  const renderTypeTag = (item: NotificationMessage, small = true) => {
    const cls = small ? 'rb:text-[10px]! rb:leading-4! rb:m-0!' : 'rb:m-0!';
    const category = getMessageCategory(item);
    if (category === 'alert') {
      return (
        <Tag color="default" className={cls}>
          {t('notificationCenter.types.alert')}
        </Tag>
      );
    }
    const typeKey = item.type === 'announcement' || item.type === 'activity' || item.type === 'system'
      ? item.type
      : 'system';
    return (
      <Tag color={typeKey === 'activity' ? 'warning' : 'default'} className={cls}>
        {t(`notificationCenter.types.${typeKey}`)}
      </Tag>
    );
  };

  const renderAlertBadges = (item: NotificationMessage, small = true) => {
    const cls = small ? 'rb:text-[10px]! rb:leading-4! rb:m-0!' : 'rb:m-0!';
    const severity = item.alert_severity && severityColors[item.alert_severity]
      ? item.alert_severity
      : null;

    let statusTag = null;
    if (item.alert_status === 'resolved') {
      statusTag = (
        <Tag color="success" className={cls}>
          {t('notificationCenter.alertStatuses.resolved')}
        </Tag>
      );
    } else if (item.alert_status) {
      statusTag = (
        <Tag color="error" className={cls}>
          {t('notificationCenter.alertStatuses.unresolved')}
        </Tag>
      );
    } else if (item.task_result) {
      const taskLabel = item.task_result === 'failed'
        ? t('notificationCenter.alertStatuses.taskFailed')
        : item.task_result;
      statusTag = (
        <Tag color="warning" className={cls}>
          {taskLabel}
        </Tag>
      );
    }

    return (
      <>
        {severity && (
          <Tag color={severityColors[severity]} className={cls}>
            {severity}
          </Tag>
        )}
        {statusTag}
      </>
    );
  };

  /* --------------------------- Detail View (In-Panel) --------------------------- */

  if (isDetailView) {
    const detail = detailState.status === 'loaded' ? detailState.detail : null;
    const isAlert = detail ? getMessageCategory(detail) === 'alert' : false;
    const businessEntry = detail ? resolveBusinessEntry(detail) : null;
    const latestProgressText = detail
      ? detail.progress
        || (detail.last_fired_at && detail.trigger_count
          ? t('notificationCenter.detail.latestProgressHit', {
              time: formatDateTime(detail.last_fired_at),
              count: detail.trigger_count,
            })
          : detail.last_fired_at
            ? formatDateTime(detail.last_fired_at)
            : null)
      : null;

    return (
      <div className={styles.panel}>
        <div className={styles.panelHeader}>
          <Button
            type="text"
            size="small"
            icon={<ArrowLeftOutlined />}
            onClick={handleBackToList}
            className="rb:px-1! rb:font-medium rb:text-[#171719]!"
          >
            {t('notificationCenter.actions.backToList')}
          </Button>
          <span className="rb:text-[12px] rb:text-[#5B6167]">
            {t('notificationCenter.detail.title')}
          </span>
        </div>
        <Divider className="rb:my-0!" />

        <div className={styles.detailBody}>
          {detailState.status === 'loading' && (
            <div className={styles.stateBox}>
              <Spin size="small" />
            </div>
          )}

          {detailState.status === 'invalid' && (
            <div className={styles.stateBox}>
              <span>{t('notificationCenter.detail.invalidOrNoAccess')}</span>
              <Button size="small" onClick={handleBackToList}>
                {t('notificationCenter.actions.backToList')}
              </Button>
            </div>
          )}

          {detailState.status === 'error' && (
            <div className={styles.stateBox}>
              <span>{t('notificationCenter.detail.loadFailed')}</span>
              <Button size="small" type="primary" onClick={() => void loadDetail(detailState.preview)}>
                {t('notificationCenter.actions.retry')}
              </Button>
            </div>
          )}

          {detail && (
            <>
              <Flex wrap align="center" gap={6} className="rb:mb-2">
                {renderTypeTag(detail, false)}
                {!isAlert && isMessagePinned(detail) && (
                  <Tag color="error" className="rb:m-0!">
                    {t('notificationCenter.priorities.pinned')}
                  </Tag>
                )}
                {isAlert && renderAlertBadges(detail, false)}
              </Flex>

              <div className="rb:text-[15px] rb:font-semibold rb:leading-[22px] rb:text-[#171719]">
                {detail.title}
              </div>

              <div className={styles.detailMetaCard}>
                {(detail.published_at || detail.reminded_at) && (
                  <div className={styles.detailMetaRow}>
                    <span className={styles.detailMetaLabel}>
                      {t('notificationCenter.detail.publishedAt')}
                    </span>
                    <span className="rb:tabular-nums">
                      {formatDateTime(detail.published_at || detail.reminded_at)}
                    </span>
                  </div>
                )}

                {(detail.workspace_name || isAlert) && (
                  <div className={styles.detailMetaRow}>
                    <span className={styles.detailMetaLabel}>
                      {t('notificationCenter.detail.scope')}
                    </span>
                    <span>
                      {detail.workspace_name || t('notificationCenter.detail.tenantScope')}
                    </span>
                  </div>
                )}

                {isAlert && detail.affected_object && (
                  <div className={styles.detailMetaRow}>
                    <span className={styles.detailMetaLabel}>
                      {t('notificationCenter.detail.affectedObject')}
                    </span>
                    <span>{detail.affected_object}</span>
                  </div>
                )}

                {isAlert && detail.impact && (
                  <div className={styles.detailMetaRow}>
                    <span className={styles.detailMetaLabel}>
                      {t('notificationCenter.detail.impact')}
                    </span>
                    <span>{detail.impact}</span>
                  </div>
                )}

                {isAlert && detail.first_fired_at && (
                  <div className={styles.detailMetaRow}>
                    <span className={styles.detailMetaLabel}>
                      {t('notificationCenter.detail.firstFiredAt')}
                    </span>
                    <span className="rb:tabular-nums">
                      {formatDateTime(detail.first_fired_at)}
                    </span>
                  </div>
                )}

                {isAlert && latestProgressText && (
                  <div className={styles.detailMetaRow}>
                    <span className={styles.detailMetaLabel}>
                      {t('notificationCenter.detail.latestProgress')}
                    </span>
                    <span>{latestProgressText}</span>
                  </div>
                )}

                {isAlert && detail.resolved_at && (
                  <div className={styles.detailMetaRow}>
                    <span className={styles.detailMetaLabel}>
                      {t('notificationCenter.detail.resolvedAt')}
                    </span>
                    <span className="rb:tabular-nums">
                      {formatDateTime(detail.resolved_at)}
                    </span>
                  </div>
                )}

                {isAlert && detail.suggestion && (
                  <div className={styles.detailMetaRow}>
                    <span className={styles.detailMetaLabel}>
                      {t('notificationCenter.detail.suggestion')}
                    </span>
                    <span>{detail.suggestion}</span>
                  </div>
                )}
              </div>

              {detail.content && (
                <div className={styles.markdown}>
                  <RbMarkdown content={detail.content} skipHtml isNeedCopy={false} />
                </div>
              )}

              {businessEntry && (
                <Flex
                  justify="flex-end"
                  gap={8}
                  className="rb:mt-4 rb:pt-3 rb:border-t rb:border-[#EBEBEB]"
                >
                  <Button
                    onClick={() => {
                      onClose?.();
                      navigate(businessEntry.path);
                    }}
                  >
                    {businessEntry.label}
                  </Button>
                </Flex>
              )}
            </>
          )}
        </div>
      </div>
    );
  }

  /* ------------------------------- List View -------------------------------- */

  const emptySubTitle = unreadOnly
    ? t('notificationCenter.empty.unread')
    : t(`notificationCenter.empty.${tab}`);

  return (
    <div className={styles.panel}>
      <div className={styles.panelHeader}>
        <span className={styles.panelTitle}>{t('notificationCenter.title')}</span>
        <Button
          type="link"
          size="small"
          className="rb:px-0!"
          loading={markingAllRead}
          disabled={markAllDisabled}
          onClick={() => void handleMarkAllRead()}
        >
          {markAllLabel}
        </Button>
      </div>

      <div className={styles.tabs} role="tablist">
        {(['all', 'notification', 'alert'] as NotificationMessageTab[]).map((item) => {
          const count =
            item === 'all'
              ? notificationStats.total
              : item === 'notification'
                ? notificationStats.notification
                : notificationStats.alert;
          return (
            <button
              key={item}
              type="button"
              role="tab"
              aria-selected={tab === item}
              className={clsx(styles.tab, tab === item && styles.tabActive)}
              onClick={() => handleTabChange(item)}
            >
              {t(`notificationCenter.tabs.${item}`)}
              <span className={styles.tabCount}>{count}</span>
            </button>
          );
        })}
      </div>

      {notificationStats.unresolved_alert_count > 0 && (
        <div className={styles.statusBar}>
          <button
            type="button"
            className={styles.statusPill}
            onClick={handleJumpUnresolvedAlerts}
          >
            <span className={styles.statusDotError} />
            <span>
              {t('notificationCenter.statusBar.unresolvedAlerts', {
                count: notificationStats.unresolved_alert_count,
              })}
            </span>
          </button>
        </div>
      )}

      <div className={styles.toolbar}>
        <Checkbox
          checked={unreadOnly}
          onChange={(event) => handleUnreadOnlyChange(event.target.checked)}
        >
          <span className="rb:text-[12px] rb:text-[#212332]">
            {t('notificationCenter.actions.unreadOnly')}
          </span>
        </Checkbox>
        <span className="rb:text-[11px] rb:text-[#8c9197]">
          {t('notificationCenter.statusBar.totalCount', { total: pagination.total })}
        </span>
      </div>

      {hasNewMessagesTip && (
        <button
          type="button"
          className={styles.newMessageBar}
          onClick={handleClickNewMessagesTip}
        >
          {t('notificationCenter.statusBar.newMessagesTip')}
        </button>
      )}

      {error && messages.length > 0 && (
        <div className={styles.inlineErrorBar}>
          <span>{t('notificationCenter.messages.listLoadFailed')}</span>
          <Button
            type="link"
            size="small"
            className="rb:px-0! rb:h-auto!"
            onClick={() => void fetchMessages(buildFilter(tab, unreadOnly), { preserveOnError: true })}
          >
            {t('notificationCenter.actions.retry')}
          </Button>
        </div>
      )}

      <div id={NOTIFICATION_SCROLL_ID} ref={listRef} className={styles.list}>
        {loading && messages.length === 0 ? (
          <div className={styles.stateBox}>
            <Spin size="small" />
          </div>
        ) : error && messages.length === 0 ? (
          <div className={styles.stateBox}>
            <span>{t('notificationCenter.messages.listLoadFailed')}</span>
            <Button
              size="small"
              type="primary"
              onClick={() => void fetchMessages(buildFilter(tab, unreadOnly))}
            >
              {t('notificationCenter.actions.retry')}
            </Button>
          </div>
        ) : messages.length === 0 ? (
          <div className="rb:py-8 rb:flex rb:flex-col rb:items-center rb:gap-2">
            <Empty size={80} subTitle={emptySubTitle} className="rb:py-2!" />
            {unreadOnly && (
              <Button size="small" onClick={() => handleUnreadOnlyChange(false)}>
                {t('notificationCenter.actions.viewAll')}
              </Button>
            )}
          </div>
        ) : (
          <InfiniteScroll
            dataLength={messages.length}
            next={handleNext}
            hasMore={pagination.hasMore}
            scrollableTarget={NOTIFICATION_SCROLL_ID}
            style={{ overflow: 'visible' }}
            loader={
              <div key="loader" className="rb:py-4 rb:flex rb:justify-center">
                <Spin size="small" />
              </div>
            }
            endMessage={
              pagination.hasMore ? null : (
                <div key="end" className="rb:py-2.5 rb:text-center rb:text-[11px] rb:text-[#B8BAC0]">
                  —{' '}
                  {unreadOnly && pagination.has_more
                    ? t('notificationCenter.empty.hasMore', { total: pagination.total })
                    : t('notificationCenter.empty.noMore')}{' '}
                  —
                </div>
              )
            }
          >
            {messages.map((item) => {
              const isAlert = getMessageCategory(item) === 'alert';
              const displayTime = item.reminded_at || item.published_at;
              return (
                <div
                  key={item.id}
                  data-notification-id={item.id}
                  className={clsx(
                    styles.item,
                    !item.is_read && styles.itemUnread,
                    highlightedId === item.id && styles.itemHighlight,
                  )}
                  role="button"
                  tabIndex={0}
                  onClick={() => handleOpenDetail(item)}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' || event.key === ' ') {
                      event.preventDefault();
                      handleOpenDetail(item);
                    }
                  }}
                >
                  <div className={styles.itemContent}>
                    <div className={styles.itemTitleLine}>
                      {!item.is_read && <span className={styles.unreadDot} />}
                      {isAlert ? (
                        renderAlertBadges(item, true)
                      ) : (
                        <>
                          {renderTypeTag(item, true)}
                          {isMessagePinned(item) && (
                            <Tag color="error" className="rb:text-[10px]! rb:leading-4! rb:m-0!">
                              {t('notificationCenter.priorities.pinned')}
                            </Tag>
                          )}
                        </>
                      )}
                      <span className={clsx(styles.itemTitle, item.is_read && styles.itemReadTitle)}>
                        {item.title}
                      </span>
                    </div>

                    {item.summary && (
                      <div className={styles.itemSummary}>{item.summary}</div>
                    )}

                    <div className={styles.itemMeta}>
                      <Space size={6} wrap>
                        {displayTime && <span>{formatDateTime(displayTime)}</span>}
                        {item.workspace_name && (
                          <span className="rb:px-1.5 rb:py-0.5 rb:rounded rb:bg-[#F3F4F6] rb:text-[#5B6167] rb:text-[10px]">
                            {item.workspace_name}
                          </span>
                        )}
                        {isAlert && item.trigger_count != null && item.trigger_count > 0 && (
                          <span className="rb:text-[#5B6167]">
                            {t('notificationCenter.statusBar.hitCount', { count: item.trigger_count })}
                          </span>
                        )}
                      </Space>
                    </div>
                  </div>
                </div>
              );
            })}
          </InfiniteScroll>
        )}
      </div>
    </div>
  );
};

export default NotificationPanel;
