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

type PostprocessKey = 'wiki' | 'faq' | 'graph';

const POSTPROCESS_ORDER: PostprocessKey[] = ['wiki', 'faq', 'graph'];

const POSTPROCESS_LABEL_KEYS: Record<PostprocessKey, Partial<Record<ProcessingStageStatus, string>>> = {
  wiki: { failed: 'wikiFailed', partial_failed: 'wikiPartialFailed' },
  faq: { failed: 'faqFailed', partial_failed: 'faqPartialFailed' },
  graph: { failed: 'graphFailed', partial_failed: 'graphPartialFailed' },
};

const isFailureStatus = (status?: ProcessingStageStatus): boolean =>
  status === 'failed' || status === 'partial_failed';

const isRunningStatus = (status?: ProcessingStageStatus): boolean =>
  status === 'pending' || status === 'running' || status === 'retry_wait';

const normalizeDetail = (value?: string | null): string => (value ?? '').trim().toLowerCase();

/**
 * Completed documents show ready unless a postprocess sub-item failed/partially failed.
 * Running or waiting sub-items stay "ready": list rows do not expose processing details.
 */
const getPostprocessDisplay = (state: ProcessingState, t: TFunction): DocumentStatusDisplay => {
  const failedEntries = POSTPROCESS_ORDER
    .map((key) => ({ key, status: state.postprocess_states?.[key] }))
    .filter((entry): entry is { key: PostprocessKey; status: ProcessingStageStatus } =>
      isFailureStatus(entry.status));

  if (failedEntries.length > 0) {
    const text = failedEntries
      .map((entry) => {
        const labelKey = POSTPROCESS_LABEL_KEYS[entry.key][entry.status];
        return labelKey ? t(`knowledgeBase.documentList.${labelKey}`) : '';
      })
      .filter(Boolean)
      .join(' / ');
    const tone: DisplayTone = failedEntries.some((entry) => entry.status === 'failed') ? 'error' : 'warning';
    return { kind: 'link', tone, text, openTrace: true, loading: false };
  }

  if (state.postprocess_status === 'failed') {
    return {
      kind: 'link',
      tone: 'error',
      text: t('knowledgeBase.documentList.postprocessFailed'),
      openTrace: true,
      loading: false,
    };
  }
  if (state.postprocess_status === 'partial_failed') {
    return {
      kind: 'link',
      tone: 'warning',
      text: t('knowledgeBase.documentList.postprocessPartialFailed'),
      openTrace: true,
      loading: false,
    };
  }

  return { kind: 'tag', status: 'success', text: t('knowledgeBase.documentList.completed'), openTrace: false, loading: false };
};

/** Resolve the running/waiting label from document_status + current_stage + status_detail. */
const getActiveDisplay = (state: ProcessingState, t: TFunction): DocumentStatusDisplay => {
  const stage = normalizeDetail(state.current_stage);
  const detail = normalizeDetail(state.status_detail);

  if (detail === 'retry_wait') {
    return {
      kind: 'link',
      tone: 'info',
      text: t('knowledgeBase.documentList.processing'),
      openTrace: true,
      loading: true,
    };
  }

  const combined = `${stage} ${detail}`;

  const isEmbedding = /embed/.test(combined) || stage === 'embedding' || detail === 'embedding';
  const isEsWrite = /es[\s_-]?writ|写入/.test(combined);

  let textKey = 'processing';
  if (isEmbedding) textKey = 'embedding';
  else if (isEsWrite || stage === 'indexing') textKey = 'indexing';
  else if (stage === 'parse') textKey = 'parsing';
  else if (stage === 'chunking') textKey = 'chunking';
  else if (stage === 'multimodal') textKey = 'multimodal';
  else if (state.document_status === 'finalizing') textKey = 'indexing';

  return {
    kind: 'link',
    tone: 'info',
    text: t(`knowledgeBase.documentList.${textKey}`),
    openTrace: true,
    loading: true,
  };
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
        return {
          kind: 'link',
          tone: 'error',
          text: t('knowledgeBase.documentList.failed'),
          openTrace: true,
          loading: false,
        };
      case 'cancelled':
        return {
          kind: 'link',
          tone: 'muted',
          text: t('knowledgeBase.documentList.cancelled'),
          openTrace: true,
          loading: false,
        };
      case 'pending':
        return {
          kind: 'link',
          tone: 'muted',
          text: t('knowledgeBase.documentList.waiting'),
          openTrace: true,
          loading: false,
        };
      case 'processing':
      case 'finalizing':
      default:
        return getActiveDisplay(state, t);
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
    return { kind: 'link', tone: 'muted', text: t('knowledgeBase.documentList.waiting'), openTrace: true, loading: false };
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
