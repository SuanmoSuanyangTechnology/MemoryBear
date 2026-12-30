import type { TFunction } from 'i18next';

import type {
  ProcessingStageStatus,
  ProcessingState,
  V1DocumentsItem,
} from '@/views/KnowledgeBase/typesDocumentV1';

export type DisplayTone = 'success' | 'error' | 'warning' | 'info' | 'muted';

export interface DocumentStatusDisplay {
  kind: 'tag' | 'link';
  /** StatusTag status for `kind: 'tag'`. */
  status?: 'success' | 'error' | 'warning' | 'default' | 'lightBlue' | 'purple';
  /** Text color tone for `kind: 'link'`. */
  tone?: DisplayTone;
  text: string;
  /** Whether clicking the status text opens the Trace drawer. */
  openTrace: boolean;
  /** Whether to show a loading animation before the text. */
  loading: boolean;
}

const WIKI_KEYS: Partial<Record<ProcessingStageStatus, string>> = {
  failed: 'wikiFailed',
  partial_failed: 'wikiPartialFailed',
  running: 'wikiRunning',
  retry_wait: 'wikiRetry',
  pending: 'wikiWaiting',
  cancelled: 'wikiCancelled',
};
const FAQ_KEYS: Partial<Record<ProcessingStageStatus, string>> = {
  failed: 'faqFailed',
  partial_failed: 'faqPartialFailed',
  running: 'faqRunning',
  retry_wait: 'faqRetry',
  pending: 'faqWaiting',
  cancelled: 'faqCancelled',
};
const GRAPH_KEYS: Partial<Record<ProcessingStageStatus, string>> = {
  failed: 'graphFailed',
  partial_failed: 'graphPartialFailed',
  running: 'graphRunning',
  retry_wait: 'graphRetry',
  pending: 'graphWaiting',
  cancelled: 'graphCancelled',
};

/** Display priority for postprocess sub-items: failed > partial failed > running > retry > cancelled > waiting. */
const STATUS_PRIORITY: Record<string, number> = {
  failed: 100,
  partial_failed: 90,
  running: 80,
  retry_wait: 70,
  cancelled: 65,
  pending: 60,
};

const TONE_MAP: Record<string, DisplayTone> = {
  failed: 'error',
  partial_failed: 'warning',
  running: 'info',
  retry_wait: 'info',
  pending: 'muted',
  cancelled: 'muted',
};

type PostprocessKey = 'wiki' | 'faq' | 'graph';

const pickPostprocess = (state: ProcessingState): { key: PostprocessKey; status: ProcessingStageStatus } | undefined => {
  const entries = (['wiki', 'faq', 'graph'] as PostprocessKey[])
    .map((key) => ({ key, status: state.postprocess_states?.[key] as ProcessingStageStatus | undefined }))
    .filter((entry): entry is { key: PostprocessKey; status: ProcessingStageStatus } =>
      Boolean(entry.status) && STATUS_PRIORITY[entry.status as string] !== undefined);
  if (!entries.length) return undefined;
  return entries.reduce((best, item) => (
    STATUS_PRIORITY[item.status as string] > STATUS_PRIORITY[best.status as string] ? item : best
  ));
};

const postprocessText = (entry: { key: PostprocessKey; status: ProcessingStageStatus }, t: TFunction): string => {
  const keys = entry.key === 'wiki' ? WIKI_KEYS : entry.key === 'faq' ? FAQ_KEYS : GRAPH_KEYS;
  const key = keys[entry.status];
  return key ? t(`knowledgeBase.documentList.${key}`) : '';
};

const isRunningStatus = (status?: ProcessingStageStatus): boolean =>
  status === 'pending' || status === 'running' || status === 'retry_wait';

const getPostprocessDisplay = (state: ProcessingState, t: TFunction): DocumentStatusDisplay => {
  const picked = pickPostprocess(state);
  if (picked) {
    const text = postprocessText(picked, t);
    return {
      kind: 'link',
      tone: TONE_MAP[picked.status] ?? 'muted',
      text,
      openTrace: true,
      loading: picked.status === 'running' || picked.status === 'retry_wait',
    };
  }
  const status = state.postprocess_status;
  if (status === 'failed') {
    return { kind: 'link', tone: 'error', text: t('knowledgeBase.documentList.postprocessFailed'), openTrace: true, loading: false };
  }
  if (status === 'partial_failed') {
    return { kind: 'link', tone: 'warning', text: t('knowledgeBase.documentList.postprocessPartialFailed'), openTrace: true, loading: false };
  }
  if (status === 'running' || status === 'retry_wait' || status === 'pending') {
    return { kind: 'link', tone: 'info', text: t('knowledgeBase.documentList.postprocessRunning'), openTrace: true, loading: status !== 'pending' };
  }
  return { kind: 'tag', status: 'success', text: t('knowledgeBase.documentList.completed'), openTrace: false, loading: false };
};

/** Resolve list status column display, preferring processing_state and postprocess_states. */
export const getDocumentStatusDisplay = (
  record: Pick<V1DocumentsItem, 'run' | 'progress' | 'processing_state'>,
  t: TFunction,
): DocumentStatusDisplay => {
  const state = record.processing_state;

  if (state) {
    switch (state.document_status) {
      case 'completed':
        return getPostprocessDisplay(state, t);
      case 'failed':
        return { kind: 'link', tone: 'error', text: t('knowledgeBase.documentList.failed'), openTrace: true, loading: false };
      case 'cancelled':
        return { kind: 'link', tone: 'muted', text: t('knowledgeBase.documentList.cancelled'), openTrace: true, loading: false };
      case 'pending':
        if (state.status_detail === 'dispatch_unknown') {
          return { kind: 'link', tone: 'warning', text: t('knowledgeBase.documentList.dispatchUnknown'), openTrace: true, loading: false };
        }
        if (state.status_detail === 'dispatch_reserved') {
          return { kind: 'link', tone: 'warning', text: t('knowledgeBase.documentList.waitingDispatch'), openTrace: true, loading: false };
        }
        return { kind: 'link', tone: 'muted', text: t('knowledgeBase.documentList.waiting'), openTrace: true, loading: false };
      case 'finalizing':
        return { kind: 'link', tone: 'info', text: t('knowledgeBase.documentList.finalizing'), openTrace: true, loading: true };
      case 'processing':
      default:
        if (state.status_detail === 'retry_wait') {
          return { kind: 'link', tone: 'warning', text: t('knowledgeBase.documentTrace.status.retry_wait'), openTrace: true, loading: true };
        }
        return { kind: 'link', tone: 'info', text: t('knowledgeBase.documentList.processing'), openTrace: true, loading: true };
    }
  }

  // Legacy data without processing_state: keep old run/progress semantics.
  if (record.run === 2) {
    return { kind: 'link', tone: 'muted', text: t('knowledgeBase.documentList.cancelled'), openTrace: true, loading: false };
  }
  const failed = record.run === 0 && typeof record.progress === 'number' && record.progress < 0;
  if (failed) {
    return { kind: 'link', tone: 'error', text: t('knowledgeBase.documentList.failed'), openTrace: true, loading: false };
  }
  if (record.progress === 1) {
    return { kind: 'tag', status: 'success', text: t('knowledgeBase.documentList.completed'), openTrace: false, loading: false };
  }
  if (record.progress === 0) {
    return { kind: 'link', tone: 'warning', text: t('knowledgeBase.documentList.waiting'), openTrace: true, loading: false };
  }
  return { kind: 'link', tone: 'info', text: t('knowledgeBase.documentList.processing'), openTrace: true, loading: true };
};

/** Dot color class for the document detail sidebar status row. */
export const getDocumentStatusDotClass = (display: DocumentStatusDisplay): string => {
  if (display.kind === 'tag') {
    switch (display.status) {
      case 'success': return 'rb:bg-[#369F21]';
      case 'error': return 'rb:bg-[#FF5D34]';
      case 'warning': return 'rb:bg-[#FF8A4C]';
      case 'lightBlue': return 'rb:bg-[#4DA8FF]';
      case 'purple': return 'rb:bg-[#9C6FFF]';
      default: return 'rb:bg-[#155EEF]';
    }
  }
  switch (display.tone) {
    case 'error': return 'rb:bg-[#C23C2C]';
    case 'warning': return 'rb:bg-[#DF871F]';
    case 'success': return 'rb:bg-[#25803D]';
    case 'muted': return 'rb:bg-[#A8A9AA]';
    default: return 'rb:bg-[#155EEF]';
  }
};

/** Whether document ingestion is still running. */
export const isIngestActive = (record: V1DocumentsItem): boolean => {
  const state = record.processing_state;
  if (state) {
    return state.document_status === 'pending'
      || state.document_status === 'processing'
      || state.document_status === 'finalizing';
  }
  if (record.run === 2) return false;
  if (typeof record.progress !== 'number') return false;
  if (record.progress < 0 || record.progress >= 1) return false;
  return true;
};

/** Whether a completed document still has running/pending postprocess sub-items. */
export const isPostprocessActive = (record: V1DocumentsItem): boolean => {
  const state = record.processing_state;
  if (!state || state.document_status !== 'completed') return false;
  return Object.values(state.postprocess_states ?? {}).some((status) => isRunningStatus(status));
};

/** Whether the row needs any polling at all. */
export const isDocumentActive = (record: V1DocumentsItem): boolean =>
  isIngestActive(record) || isPostprocessActive(record);

/** Signature used to detect progress during polling backoff. */
export const getDocumentProgressSignature = (record: V1DocumentsItem): string => {
  const state = record.processing_state;
  if (state) {
    return [
      record.id,
      state.run_id ?? '',
      state.run_seq ?? '',
      state.revision ?? '',
      state.document_status,
      state.current_stage ?? '',
      state.status_detail ?? '',
      state.postprocess_status ?? '',
      JSON.stringify(state.postprocess_states ?? {}),
    ].join('|');
  }
  return [record.id, record.run, record.progress, record.updated_at ?? ''].join('|');
};
