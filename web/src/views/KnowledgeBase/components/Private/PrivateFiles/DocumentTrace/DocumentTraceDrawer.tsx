import { forwardRef, useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState } from 'react';
import { App, Button, Empty, Flex, Skeleton, Tooltip } from 'antd';
import { ReloadOutlined } from '@ant-design/icons';
import axios from 'axios';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import { getDocumentTraceV1, rechunkDocumentV1 } from '@/api/knowledgeBaseDocument';
import RbDrawer from '@/components/RbDrawer';
import { usePermission } from '@/hooks/usePermission';
import { formatDateTime } from '@/utils/format';
import { getFileIconClassByExtension } from '@/utils/fileIcon';
import type { V1DocumentTrace, V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';
import DocumentTraceTimeline from './TraceTimeline';
import {
  BADGE_CLASS,
  BADGE_STATUS_CLASS,
  MAX_SYNC_FOLLOWUPS,
  NOTICE_CLASS,
  POLL_INTERVAL_MS,
  STATUS_KEYS,
  SUMMARY_STRONG_CLASS,
  SYNC_FOLLOWUP_FIRST_MS,
  SYNC_FOLLOWUP_SECOND_MS,
  getDrawerClassNames,
} from './display';
import {
  buildDocumentTrace,
  formatTraceDuration,
  getProcessingStateSignature,
  isInaccessibleError,
  isNewerTrace,
  type DocumentTrace,
} from './utils';

export interface DocumentTraceDrawerRef {
  handleOpen: (document: V1DocumentsItem) => void;
}

interface DocumentTraceDrawerProps {
  knowledgeBaseId: string;
  /** Called after a retry request succeeds so the list can reload. */
  onRefreshList?: () => void;
  /** Jump to a Wiki page from the postprocess Wiki list. */
  onOpenWikiPage?: (pageId: string) => Promise<boolean> | void;
  /** Notifies the parent when the drawer opens or closes. */
  onOpenChange?: (open: boolean) => void;
}

const DocumentTraceDrawer = forwardRef<DocumentTraceDrawerRef, DocumentTraceDrawerProps>(({
  knowledgeBaseId,
  onRefreshList,
  onOpenWikiPage,
  onOpenChange,
}, ref) => {
  const { t } = useTranslation();
  const { message: messageApi } = App.useApp();
  const { hasAction } = usePermission();
  const canRetry = hasAction('business.knowledge:reparse');
  const [visible, setVisible] = useState(false);
  const [document, setDocument] = useState<V1DocumentsItem | null>(null);
  const [response, setResponse] = useState<V1DocumentTrace | null>(null);
  const [refreshedAt, setRefreshedAt] = useState(Date.now());
  const [expanded, setExpanded] = useState<boolean | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const [loadError, setLoadError] = useState<'unavailable' | 'error' | 'stale' | null>(null);
  const [isSmallScreen, setIsSmallScreen] = useState(() =>
    typeof window !== 'undefined'
    && typeof window.matchMedia === 'function'
    && window.matchMedia('(max-width: 640px)').matches);
  const documentRef = useRef<V1DocumentsItem | null>(null);
  const responseRef = useRef<V1DocumentTrace | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const requestSeqRef = useRef(0);
  const visibleRef = useRef(false);
  const followUpCountRef = useRef(0);
  const followUpTimerRef = useRef<number | null>(null);
  const stateSignatureRef = useRef<string | null>(null);
  const refreshListRef = useRef(onRefreshList);
  refreshListRef.current = onRefreshList;

  useEffect(() => {
    if (typeof window.matchMedia !== 'function') return undefined;
    const media = window.matchMedia('(max-width: 640px)');
    const handleChange = (event: MediaQueryListEvent) => setIsSmallScreen(event.matches);
    media.addEventListener('change', handleChange);
    return () => media.removeEventListener('change', handleChange);
  }, []);

  const key = useCallback((name: string, params?: Record<string, string | number>) =>
    t(`knowledgeBase.documentTrace.${name}`, params ?? {}), [t]);

  const clearFollowUp = useCallback(() => {
    if (followUpTimerRef.current !== null) {
      window.clearTimeout(followUpTimerRef.current);
      followUpTimerRef.current = null;
    }
  }, []);

  /** Reload the list while the drawer stays open whenever the processing state moves to a new value. */
  const notifyListOnStateChange = useCallback((nextTrace: V1DocumentTrace) => {
    const nextSignature = getProcessingStateSignature(nextTrace);
    const previousSignature = stateSignatureRef.current;
    stateSignatureRef.current = nextSignature;
    if (previousSignature === null || previousSignature === nextSignature) return;
    if (!visibleRef.current) return;
    refreshListRef.current?.();
  }, []);

  const abortInFlight = useCallback(() => {
    abortRef.current?.abort();
    abortRef.current = null;
  }, []);

  const fetchTrace = useCallback((silent = false, manual = false): Promise<void> => {
    const current = documentRef.current;
    if (!current?.id) return Promise.resolve();
    const kbId = current.kb_id || knowledgeBaseId;
    if (!kbId) return Promise.resolve();
    abortInFlight();
    const controller = new AbortController();
    abortRef.current = controller;
    const seq = ++requestSeqRef.current;
    if (!silent) setRefreshing(true);
    if (manual) {
      clearFollowUp();
      followUpCountRef.current = 0;
    }
    return getDocumentTraceV1(kbId, current.id, controller.signal)
      .then((next) => {
        if (seq !== requestSeqRef.current || controller.signal.aborted) return;
        const previous = responseRef.current;
        if (!isNewerTrace(next, previous)) return;
        responseRef.current = next;
        setResponse(next);
        setLoadError(null);
        notifyListOnStateChange(next);
      })
      .catch((error) => {
        if (seq !== requestSeqRef.current || controller.signal.aborted || axios.isCancel(error)) return;
        if (isInaccessibleError(error)) {
          responseRef.current = null;
          setResponse(null);
          setLoadError('unavailable');
          return;
        }
        setLoadError(responseRef.current ? 'stale' : 'error');
      })
      .finally(() => {
        if (seq !== requestSeqRef.current) return;
        setRefreshedAt(Date.now());
        if (!silent) setRefreshing(false);
      });
  }, [abortInFlight, clearFollowUp, knowledgeBaseId, notifyListOnStateChange]);

  useImperativeHandle(ref, () => ({
    handleOpen: (item) => {
      abortInFlight();
      requestSeqRef.current += 1;
      clearFollowUp();
      followUpCountRef.current = 0;
      documentRef.current = item;
      responseRef.current = null;
      visibleRef.current = true;
      stateSignatureRef.current = item.processing_state
        ? getProcessingStateSignature(item.processing_state)
        : null;
      setDocument(item);
      setResponse(null);
      setLoadError(null);
      setExpanded(null);
      setRefreshedAt(Date.now());
      setVisible(true);
      onOpenChange?.(true);
      void fetchTrace(false, true);
    },
  }), [abortInFlight, clearFollowUp, fetchTrace, onOpenChange]);

  useEffect(() => () => {
    abortInFlight();
    clearFollowUp();
  }, [abortInFlight, clearFollowUp]);

  // Stop polling when the drawer closes or the page is hidden.
  useEffect(() => {
    if (!visible) return undefined;
    const handleVisibility = () => {
      if (window.document.visibilityState === 'visible') {
        fetchTrace(true);
      }
    };
    window.document.addEventListener('visibilitychange', handleVisibility);
    return () => window.document.removeEventListener('visibilitychange', handleVisibility);
  }, [visible, fetchTrace]);

  const trace: DocumentTrace | null = useMemo(() => (response ? buildDocumentTrace(response) : null), [response]);

  // Poll every 3 seconds from the end of the previous request while the document or postprocess is running.
  useEffect(() => {
    if (!visible || !trace?.active || loadError === 'unavailable') return undefined;
    let cancelled = false;
    let timer: number | undefined;
    const scheduleNext = () => {
      if (cancelled || !visibleRef.current) return;
      timer = window.setTimeout(tick, POLL_INTERVAL_MS);
    };
    const tick = () => {
      if (cancelled || !visibleRef.current) return;
      if (window.document.visibilityState === 'hidden') {
        scheduleNext();
        return;
      }
      fetchTrace(true).then(() => {
        if (!cancelled) scheduleNext();
      });
    };
    scheduleNext();
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [visible, trace?.active, fetchTrace]);

  // After the terminal state, if trace_status is still syncing/partial, re-query at most twice:
  // first after 3s, then after 60s when still syncing.
  useEffect(() => {
    if (!visible || !response || !trace || trace.active) return undefined;
    const traceStatus = response.trace_status;
    if (traceStatus !== 'syncing' && traceStatus !== 'partial') return undefined;
    if (followUpCountRef.current >= MAX_SYNC_FOLLOWUPS) return undefined;
    const delay = followUpCountRef.current === 0 ? SYNC_FOLLOWUP_FIRST_MS : SYNC_FOLLOWUP_SECOND_MS;
    clearFollowUp();
    followUpTimerRef.current = window.setTimeout(() => {
      followUpTimerRef.current = null;
      if (!visibleRef.current) return;
      followUpCountRef.current += 1;
      fetchTrace(true);
    }, delay);
    return clearFollowUp;
  }, [visible, response, trace, clearFollowUp, fetchTrace]);

  const effectiveExpanded = expanded ?? Boolean(trace?.defaultExpanded);

  const handleClose = () => {
    visibleRef.current = false;
    abortInFlight();
    clearFollowUp();
    requestSeqRef.current += 1;
    setVisible(false);
    documentRef.current = null;
    responseRef.current = null;
    stateSignatureRef.current = null;
    setDocument(null);
    setResponse(null);
    setLoadError(null);
    onOpenChange?.(false);
  };

  const handleOpenWikiPage = async (pageId: string) => {
    const result = await onOpenWikiPage?.(pageId);
    if (result !== false) {
      handleClose();
    }
  };

  const handleRetry = () => {
    const current = documentRef.current;
    if (!current?.id || retrying) return;
    if (!canRetry) {
      messageApi.warning(t('common.permissionDenied'));
      return;
    }
    setRetrying(true);
    rechunkDocumentV1(current.id)
      .then((result) => {
        if (result.processing.status === 'dispatch_unknown') {
          messageApi.warning(key('retryDispatchUnknown'));
        } else if (result.processing.status === 'dispatch_failed') {
          messageApi.error(key('retryFailed'));
        } else if (result.processing.status === 'already_processing') {
          messageApi.info(key('retryAlreadyProcessing'));
        } else {
          messageApi.success(key('retrySuccess'));
        }
        onRefreshList?.();
        followUpCountRef.current = 0;
        fetchTrace(true, true);
      })
      .catch(() => {
        messageApi.error(key('retryFailed'));
      })
      .finally(() => setRetrying(false));
  };

  const renderContent = () => {
    if (!document) return null;
    if (loadError === 'unavailable') {
      return (
        <Flex vertical align="center" gap={12} className="rb:py-12!">
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={key('unavailable')} />
        </Flex>
      );
    }
    if (!trace) {
      if (loadError === 'error') {
        return (
          <Flex vertical align="center" gap={12} className="rb:py-12!">
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={key('error')} />
            <Button onClick={() => fetchTrace(false, true)} loading={refreshing}>
              {key('retryLoad')}
            </Button>
          </Flex>
        );
      }
      return <Skeleton active paragraph={{ rows: 6 }} />;
    }
    if (response && !response.run_id) {
      return (
        <Flex vertical align="center" gap={8} className="rb:py-12!">
          <Empty
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description={(
              <>
                <div className="rb:font-medium rb:text-gray-800">{key('missing')}</div>
                <div className="rb:mt-1 rb:text-[12px] rb:text-gray-500">{key('missingHint')}</div>
              </>
            )}
          />
        </Flex>
      );
    }
    const { issue, stages } = trace;
    const activeStage = stages.find((stage) => stage.status === 'running' || stage.status === 'retry_wait');
    const isWaiting = trace.status === 'pending' || trace.status === 'waiting_dispatch' || trace.status === 'dispatch_unknown';
    const isCancelled = trace.status === 'cancelled';
    const issueReason = issue?.reason
      ?? (issue?.reasonKey ? key(`issue.${issue.reasonKey}`) : '');
    const badgeText = key(`status.${STATUS_KEYS[trace.status]}`);
    const badgeClass = clsx(
      BADGE_CLASS,
      BADGE_STATUS_CLASS[trace.status] ?? 'rb:bg-[#F1F2F4] rb:text-gray-600',
    );
    const activeStageName = trace.currentStageKey
      ? key(`stages.${trace.currentStageKey}`)
      : activeStage ? key(`stages.${activeStage.nameKey}`) : undefined;
    const noticeKey = trace.status === 'dispatch_unknown'
      ? 'dispatchUnknown'
      : trace.status === 'waiting_dispatch' ? 'waitingDispatch' : 'waiting';

    return (
      <>
        <Flex
          align="center"
          wrap={isSmallScreen}
          gap={isSmallScreen ? 6 : 10}
          className="rb:min-w-0 rb:shrink-0"
        >
          <div
            className={`rb:size-5 rb:shrink-0 rb:bg-cover ${getFileIconClassByExtension(document.file_ext, document.file_name)}`}
          />
          <span
            className="rb:min-w-0 rb:truncate rb:text-[14px] rb:font-medium rb:max-sm:grow rb:max-sm:basis-0"
            title={document.file_name}
          >
            {document.file_name}
          </span>
          <span className={badgeClass} data-status={trace.status}>{badgeText}</span>
          <Flex
            align="center"
            justify={isSmallScreen ? 'flex-end' : undefined}
            gap={6}
            className="rb:ml-auto! rb:shrink-0 rb:text-[12px] rb:text-gray-600 rb:tabular-nums rb:max-sm:w-full"
          >
            {loadError === 'stale' && (
              <span className="rb:text-[#935310]">{key('stale')}</span>
            )}
            <span>
              {trace.active ? key('refreshAuto') : key('refreshRecent')}{' '}
              {formatDateTime(refreshedAt, 'HH:mm:ss')}
            </span>
            <Tooltip title={key('refreshTooltip')}>
              <Button
                type="text"
                size="small"
                icon={<ReloadOutlined />}
                loading={refreshing}
                aria-label={key('refreshAriaLabel')}
                onClick={() => fetchTrace(false, true)}
              />
            </Tooltip>
          </Flex>
        </Flex>

        {issue && (
          <Flex
            align={isSmallScreen ? 'start' : 'center'}
            vertical={isSmallScreen}
            justify="space-between"
            gap={12}
            role="alert"
            className={clsx(
              'rb:mb-4! rb:px-4! rb:py-3! rb:rounded-lg rb:text-[13px] rb:leading-5 rb:wrap-anywhere',
              issue.severity === 'partial_failed' ? 'rb:bg-[#FFF7E8]' : 'rb:bg-[#FFF5F2]',
            )}
          >
            <div>
              <strong
                className={clsx(
                  'rb:font-medium',
                  issue.severity === 'partial_failed' ? 'rb:text-[#935310]' : 'rb:text-[#C23C2C]',
                )}
              >
                {key(`issue.${issue.titleKey}`)}
              </strong>
              {issue.code && (
                <code
                  className={clsx(
                    'rb:inline-block rb:ml-2 rb:text-[12px] rb:max-sm:block rb:max-sm:ml-0',
                    issue.severity === 'partial_failed' ? 'rb:text-[#935310]' : 'rb:text-[#C23C2C]',
                  )}
                >
                  {issue.code}
                </code>
              )}
              <p className="rb:mt-1 rb:mb-0">{issueReason}</p>
              <p className="rb:mt-1 rb:mb-0 rb:text-gray-600">{key(`issue.${issue.adviceKey}`)}</p>
            </div>
            {canRetry && (
              <Button size="small" onClick={handleRetry} loading={retrying}>
                {key('issue.retry')}
              </Button>
            )}
          </Flex>
        )}

        {isWaiting && (
          <p className={`${NOTICE_CLASS} rb:bg-[#F6F7F9] rb:text-gray-600`}>
            {key(noticeKey)}
          </p>
        )}

        {isCancelled && (
          <p className={`${NOTICE_CLASS} rb:bg-[#F6F7F9] rb:text-gray-600`}>{key('cancelledNote')}</p>
        )}

        {!isCancelled && (
          <>
            <Flex
              wrap
              gap={isSmallScreen ? 12 : 24}
              aria-live="polite"
              className="rb:mt-3! rb:mb-5! rb:text-[12px] rb:leading-4.5 rb:text-gray-600 rb:tabular-nums"
            >
              <span>
                {key('summary.totalDuration')}{' '}
                <strong className={SUMMARY_STRONG_CLASS}>{formatTraceDuration(trace.totalMs)}</strong>
              </span>
              <span>
                {key('summary.completedStages')}{' '}
                <strong className={SUMMARY_STRONG_CLASS}>
                  {trace.hasStageRecords
                    ? `${trace.completedCount} / ${trace.enabledCount}`
                    : key('summary.notRecorded')}
                </strong>
              </span>
              {!isWaiting && activeStageName && trace.documentStatus !== 'completed' && (
                <span>
                  {key('summary.currentStage')}{' '}
                  <strong className={SUMMARY_STRONG_CLASS}>{activeStageName}</strong>
                </span>
              )}
              {trace.failedCount > 0 && (
                <span className="rb:text-[#C23C2C]">
                  {key('summary.failedCount')}{' '}
                  <strong className={SUMMARY_STRONG_CLASS}>{trace.failedCount}</strong>
                </span>
              )}
            </Flex>

            <DocumentTraceTimeline
              trace={trace}
              t={t}
              expanded={effectiveExpanded}
              onToggleExpanded={() => setExpanded(!effectiveExpanded)}
              onRetry={handleRetry}
              retrying={retrying}
              canRetry={canRetry}
              onOpenWikiPage={onOpenWikiPage ? handleOpenWikiPage : undefined}
            />
          </>
        )}
      </>
    );
  };

  return (
    <RbDrawer
      title={(
        <span className="rb:text-[16px] rb:leading-6 rb:text-gray-800">
          {key('title')}
        </span>
      )}
      open={visible}
      width={880}
      footer={null}
      classNames={getDrawerClassNames(isSmallScreen)}
      onClose={handleClose}
    >
      {renderContent()}
    </RbDrawer>
  );
});

DocumentTraceDrawer.displayName = 'DocumentTraceDrawer';

export default DocumentTraceDrawer;
