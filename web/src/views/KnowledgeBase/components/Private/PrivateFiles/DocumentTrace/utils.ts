import { isAxiosError } from 'axios';
import type {
  DocumentStageCode,
  DocumentStatus,
  ProcessingStageStatus,
  TraceFaqBatchDetail,
  TraceStage as ApiTraceStage,
  TraceStageChild,
  TraceWikiPageDetail,
  V1DocumentTrace,
} from '@/views/KnowledgeBase/typesDocumentV1';

import type {
  DocumentTrace,
  TraceIssue,
  TraceOutputGroup,
  TraceOutputItem,
  TraceOutputKey,
  TraceOverallStatus,
  TraceRowStatus,
  TraceStage,
  TraceStageId,
} from './types';

export type {
  DocumentTrace,
  TraceIssue,
  TraceOutputGroup,
  TraceOutputItem,
  TraceOutputKey,
  TraceOverallStatus,
  TraceRowStatus,
  TraceStage,
  TraceStageId,
} from './types';

const STAGE_ORDER: Array<{ code: DocumentStageCode; id: TraceStageId; nameKey: TraceStageId }> = [
  { code: 'parse', id: 'parse', nameKey: 'parse' },
  { code: 'chunking', id: 'chunk', nameKey: 'chunk' },
  { code: 'multimodal', id: 'multimodal', nameKey: 'multimodal' },
  { code: 'indexing', id: 'vector', nameKey: 'vector' },
  { code: 'postprocess', id: 'postprocess', nameKey: 'postprocess' },
];

/** Keep graph ahead of potentially long Wiki/FAQ lists so graph timing stays visible. */
const GROUP_ORDER: TraceOutputKey[] = ['graph', 'wiki', 'faq'];
const FAILURE_DETAIL_CODES = ['wiki_failed', 'wiki_partial_failed', 'faq_failed', 'faq_partial_failed', 'graph_failed'];

/** Whether an error indicates the document was deleted or access was revoked (401/403/404 or legacy codes). */
export const isInaccessibleError = (error: unknown): boolean => {
  const status = isAxiosError(error) ? error.response?.status : undefined;
  const code = isAxiosError(error)
    ? (error.response?.data as { code?: number } | undefined)?.code
    : (error as { code?: number } | undefined)?.code;
  return status === 401 || status === 403 || status === 404 || code === 3001 || code === 4003 || code === 4004;
};

const toRowStatus = (status?: ProcessingStageStatus | null): TraceRowStatus => {
  if (!status) return 'unrecorded';
  return status === 'succeeded' ? 'completed' : status;
};

const isFailure = (status?: TraceRowStatus | null): boolean =>
  status === 'failed' || status === 'partial_failed';

const isActiveStatus = (status?: TraceRowStatus | ProcessingStageStatus | null): boolean =>
  status === 'pending' || status === 'running' || status === 'retry_wait';

const parseTime = (value?: string | number | null): number | undefined => {
  if (typeof value === 'number') return Number.isFinite(value) ? value : undefined;
  if (!value) return undefined;
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? undefined : parsed;
};

/** Resolve a row's absolute start/end from API timestamps, falling back to duration or current time when running. */
const resolveSpan = (
  startedAt?: string | number | null,
  endedAt?: string | number | null,
  durationMs?: number | null,
  running = false,
  now?: number,
): { startAtMs?: number; endAtMs?: number } => {
  const startAtMs = parseTime(startedAt);
  const ended = parseTime(endedAt);
  const hasDuration = typeof durationMs === 'number' && Number.isFinite(durationMs);
  if (startAtMs !== undefined && ended !== undefined) {
    return { startAtMs, endAtMs: Math.max(ended, startAtMs) };
  }
  if (startAtMs !== undefined && hasDuration) {
    return { startAtMs, endAtMs: startAtMs + Math.max(durationMs, 0) };
  }
  if (ended !== undefined && hasDuration) {
    return { startAtMs: ended - Math.max(durationMs, 0), endAtMs: ended };
  }
  if (startAtMs !== undefined && running && now !== undefined) {
    return { startAtMs, endAtMs: Math.max(now, startAtMs) };
  }
  if (startAtMs !== undefined) return { startAtMs };
  return {};
};

const findStage = (stages: ApiTraceStage[], code: string) =>
  stages.find((stage) => stage.code === code);

const findChild = (stage: ApiTraceStage | undefined, code: string): TraceStageChild | undefined =>
  stage?.children?.find((child) => child.code === code);

const buildDetailItems = (
  details: Array<TraceWikiPageDetail | TraceFaqBatchDetail>,
  batch: boolean,
  now?: number,
): TraceOutputItem[] => details.map((detail, index) => {
  const questions = batch ? ((detail as TraceFaqBatchDetail).questions ?? []).filter(Boolean) : [];
  const status = toRowStatus(detail.status);
  const span = resolveSpan(detail.started_at, detail.ended_at, detail.duration_ms, status === 'running' || status === 'retry_wait', now);
  const jobId = batch ? (detail as TraceFaqBatchDetail).job_id : undefined;
  return {
    id: detail.page_id || jobId || `item-${index}`,
    title: detail.title || '—',
    pageId: detail.page_id || undefined,
    status,
    ...span,
    durationMs: typeof detail.duration_ms === 'number' ? detail.duration_ms : undefined,
    questions,
    isBatch: batch,
  };
});

const aggregateItemsStatus = (items: TraceOutputItem[]): TraceRowStatus => {
  if (!items.length) return 'unrecorded';
  const hasFailed = items.some((item) => item.status === 'failed');
  const hasPartial = items.some((item) => item.status === 'partial_failed');
  const hasSucceeded = items.some((item) => item.status === 'completed');
  if (hasFailed) return hasSucceeded || hasPartial ? 'partial_failed' : 'failed';
  if (hasPartial) return 'partial_failed';
  if (hasSucceeded && items.every((item) => item.status === 'completed')) return 'completed';
  const active = items.find((item) => isActiveStatus(item.status));
  if (active) return active.status;
  return items[0].status;
};

const mentionStatus = (statusDetail: string | null | undefined, key: TraceOutputKey): ProcessingStageStatus | undefined => {
  if (!statusDetail) return undefined;
  if (statusDetail === `${key}_partial_failed`) return 'partial_failed';
  if (statusDetail === `${key}_failed`) return 'failed';
  return undefined;
};

const buildGroups = (
  trace: V1DocumentTrace,
  postprocessStage: ApiTraceStage | undefined,
  now?: number,
): TraceOutputGroup[] => {
  const details = trace.postprocess_details;
  const wikiPages = details?.wiki_pages ?? [];
  const faqBatches = details?.faq_batches ?? [];

  return GROUP_ORDER.flatMap((key) => {
    const child = findChild(postprocessStage, key);
    const stateStatus = trace.postprocess_states?.[key];
    const mention = mentionStatus(trace.status_detail, key);
    const groupDetails: Array<TraceWikiPageDetail | TraceFaqBatchDetail> = key === 'wiki'
      ? wikiPages
      : key === 'faq'
        ? faqBatches
        : [];
    const wikiMapChild = key === 'wiki'
      ? child?.children?.find((step) => step.code === 'wiki_map')
      : undefined;
    if (!child && !stateStatus && !mention && groupDetails.length === 0 && !wikiMapChild) return [];

    const items: TraceOutputItem[] = [];
    if (wikiMapChild) {
      const mapStatus = toRowStatus(wikiMapChild.status);
      const mapSpan = resolveSpan(
        wikiMapChild.started_at,
        wikiMapChild.ended_at,
        wikiMapChild.duration_ms,
        mapStatus === 'running' || mapStatus === 'retry_wait',
        now,
      );
      items.push({
        id: 'wiki_map',
        title: '',
        status: mapStatus,
        ...mapSpan,
        durationMs: typeof wikiMapChild.duration_ms === 'number' ? wikiMapChild.duration_ms : undefined,
        questions: [],
        isWikiMap: true,
        tooltipHintKey: 'mapTimeBasis',
      });
    }
    if (key !== 'graph') {
      items.push(...buildDetailItems(groupDetails, key === 'faq', now));
    }
    const status = child?.status
      ? toRowStatus(child.status)
      : stateStatus
        ? toRowStatus(stateStatus)
        : mention
          ? toRowStatus(mention)
          : aggregateItemsStatus(items);
    const span = resolveSpan(
      child?.started_at,
      child?.ended_at,
      child?.duration_ms,
      status === 'running' || status === 'retry_wait',
      now,
    );
    const group: TraceOutputGroup = {
      id: key,
      tagKey: key,
      nameKey: key,
      status,
      ...span,
      durationMs: typeof child?.duration_ms === 'number' ? child.duration_ms : undefined,
      errorCode: child?.error_code ?? undefined,
      message: child?.message ?? undefined,
      items,
    };
    return [group];
  });
};

const resolvePostprocessStatus = (trace: V1DocumentTrace): ProcessingStageStatus | undefined => {
  if (trace.postprocess_status) return trace.postprocess_status;
  const states = trace.postprocess_states ? Object.values(trace.postprocess_states).filter(Boolean) : [];
  if (!states.length) return undefined;
  const hasFailure = states.some((status) => isFailure(toRowStatus(status)));
  if (hasFailure) {
    return states.every((status) => status === 'failed') ? 'failed' : 'partial_failed';
  }
  if (states.some((status) => isActiveStatus(status))) {
    return states.find((status) => status === 'running')
      ?? states.find((status) => status === 'retry_wait')
      ?? 'pending';
  }
  if (states.every((status) => status === 'succeeded')) return 'succeeded';
  return states[0];
};

const resolveAdviceKey = (key: TraceOutputKey | undefined, code: string | undefined, text: string): string => {
  if (key === 'graph' || /graph/i.test(code ?? '') || /graph/i.test(text)) return 'adviceGraph';
  if (key === 'faq' || /faq/i.test(code ?? '') || /faq/i.test(text)) return 'adviceFaq';
  if (/timeout/i.test(code ?? '') || /超时|timeout/i.test(text)) return 'adviceTimeout';
  if (/page.?limit/i.test(code ?? '')) return 'advicePageLimit';
  if (/dispatch/i.test(code ?? '')) return 'adviceDispatch';
  if (key === 'wiki' || /wiki/i.test(code ?? '') || /wiki/i.test(text)) return 'adviceWikiConfig';
  return 'advicePostprocess';
};

/** Advice shown for a failed parsing/import round, preferring import dispatch and limit/timeout guidance. */
const resolveProcessingAdvice = (
  isImport: boolean,
  code: string | undefined,
  reason: string | undefined,
): string => {
  if (isImport) return 'adviceDispatch';
  if (/page.?limit/i.test(code ?? '') || /page.?limit/i.test(reason ?? '')) return 'advicePageLimit';
  if (/timeout/i.test(code ?? '') || /timeout|超时/i.test(reason ?? '')) return 'adviceTimeout';
  return 'adviceProcessing';
};

const buildIssue = (
  trace: V1DocumentTrace,
  postprocessStage: ApiTraceStage | undefined,
  groups: TraceOutputGroup[],
): TraceIssue | undefined => {
  const docStatus: DocumentStatus = trace.document_status;
  const statusDetail = trace.status_detail ?? '';
  const failedGroup = groups.find((group) => isFailure(group.status))
    ?? groups.find((group) => group.items.some((item) => isFailure(item.status)));
  const failedItem = groups.flatMap((group) => group.items).find((item) => isFailure(item.status));
  const failedChild = postprocessStage?.children?.find((child) => isFailure(toRowStatus(child.status)));
  const failedStateKey = Object.entries(trace.postprocess_states ?? {})
    .find(([, status]) => isFailure(toRowStatus(status)))?.[0] as TraceOutputKey | undefined;
  const detailMention = FAILURE_DETAIL_CODES.find((code) => statusDetail === code);
  const postprocessFailed = isFailure(toRowStatus(postprocessStage?.status))
    || isFailure(toRowStatus(trace.postprocess_status))
    || Boolean(failedGroup)
    || Boolean(failedItem)
    || Boolean(failedChild)
    || Boolean(failedStateKey)
    || Boolean(detailMention);

  if (docStatus === 'completed' && postprocessFailed) {
    const subject: TraceOutputKey | undefined = detailMention?.startsWith('graph')
      ? 'graph'
      : detailMention?.startsWith('faq')
        ? 'faq'
        : detailMention?.startsWith('wiki')
          ? 'wiki'
          : failedGroup?.id ?? failedStateKey ?? (failedChild?.code as TraceOutputKey | undefined);
    const partial = trace.postprocess_status === 'partial_failed'
      || postprocessStage?.status === 'partial_failed'
      || detailMention?.endsWith('partial_failed') === true
      || failedGroup?.status === 'partial_failed'
      || Boolean(failedItem) && groups.some((group) => group.items.some((item) => item.status === 'completed'));
    const code = failedChild?.error_code ?? failedGroup?.errorCode ?? undefined;
    const reason = failedChild?.message ?? failedGroup?.message ?? undefined;
    const adviceKey = resolveAdviceKey(subject, code, `${statusDetail} ${reason ?? ''}`);
    return {
      scope: 'postprocess',
      severity: partial ? 'partial_failed' : 'failed',
      titleKey: partial ? 'postprocessPartialTitle' : 'postprocessTitle',
      code,
      reason,
      reasonKey: reason ? undefined : 'postprocessReason',
      adviceKey,
    };
  }

  if (docStatus === 'failed') {
    const failedStage = trace.stages?.find((stage) => isFailure(toRowStatus(stage.status)));
    const code = trace.error_code ?? failedStage?.error_code ?? undefined;
    const reason = failedStage?.message ?? undefined;
    const neverStarted = !trace.started_at && !(trace.stages ?? []).some((stage) => Boolean(stage.started_at));
    const isImport = code === 'KB_TASK_DISPATCH_FAILED' || neverStarted;
    const adviceKey = resolveProcessingAdvice(isImport, code, reason);
    return {
      scope: 'processing',
      severity: 'failed',
      titleKey: isImport ? 'importTitle' : 'processingTitle',
      code,
      reason,
      reasonKey: reason ? undefined : (isImport ? 'dispatchReason' : 'processingReason'),
      adviceKey,
    };
  }

  return undefined;
};

const resolveOverall = (
  trace: V1DocumentTrace,
  postprocessStatus: ProcessingStageStatus | undefined,
  postprocessActive: boolean,
  postprocessFailed: boolean,
  postprocessPartial: boolean,
): { overall: TraceOverallStatus; row: TraceRowStatus } => {
  const detail = trace.status_detail ?? '';
  const docStatus = trace.document_status;
  if (docStatus === 'cancelled') return { overall: 'cancelled', row: 'cancelled' };
  if (docStatus === 'failed') return { overall: 'failed', row: 'failed' };
  if (docStatus === 'pending') {
    if (detail === 'dispatch_unknown' || trace.task_status === 'dispatch_unknown') {
      return { overall: 'dispatch_unknown', row: 'pending' };
    }
    if (detail === 'dispatch_reserved' || trace.task_status === 'reserved') {
      return { overall: 'waiting_dispatch', row: 'pending' };
    }
    return { overall: 'pending', row: 'pending' };
  }
  if (docStatus === 'processing') {
    if (detail === 'retry_wait' || trace.task_status === 'retry_wait') {
      return { overall: 'retry_wait', row: 'retry_wait' };
    }
    return { overall: 'running', row: 'running' };
  }
  if (docStatus === 'finalizing') return { overall: 'finalizing', row: 'running' };
  // document_status=completed means the file is indexed; postprocess does not change the document status,
  // but the drawer badge and total row reflect postprocess progress/failure like the prototype.
  if (postprocessActive) {
    const retry = postprocessStatus === 'retry_wait'
      || Object.values(trace.postprocess_states ?? {}).includes('retry_wait');
    return retry
      ? { overall: 'retry_wait', row: 'retry_wait' }
      : { overall: 'running', row: 'running' };
  }
  if (postprocessFailed) {
    return postprocessPartial
      ? { overall: 'partial_failed', row: 'partial_failed' }
      : { overall: 'failed', row: 'failed' };
  }
  return { overall: 'completed', row: 'completed' };
};

/** Plot origin for the current round: the run's own started_at, never the earliest child stage. */
const computeOrigin = (trace: V1DocumentTrace): number | undefined => parseTime(trace.started_at);

const computeTotalMs = (trace: V1DocumentTrace, origin: number | undefined): number | undefined => {
  if (typeof trace.total_duration_ms === 'number') return trace.total_duration_ms;
  if (typeof trace.ingest_duration_ms === 'number') return trace.ingest_duration_ms;
  const ends = [
    ...(trace.stages ?? []).map((stage) => parseTime(stage.ended_at)),
    ...(trace.postprocess_details?.wiki_pages ?? []).map((page) => parseTime(page.ended_at)),
    ...(trace.postprocess_details?.faq_batches ?? []).map((batch) => parseTime(batch.ended_at)),
    parseTime(trace.ingest_finished_at),
  ].filter((value): value is number => value !== undefined);
  if (origin !== undefined && ends.length) return Math.max(Math.max(...ends) - origin, 0);
  return undefined;
};

/** Latest end timestamp across rows and the documented total duration, for axis sizing/alignment. */
const computeEndAtMs = (
  trace: V1DocumentTrace,
  origin: number | undefined,
  totalMs: number | undefined,
  stages: TraceStage[],
  groups: TraceOutputGroup[],
): number | undefined => {
  const ends: number[] = [];
  if (origin !== undefined && totalMs !== undefined) ends.push(origin + Math.max(totalMs, 0));
  stages.forEach((stage) => {
    if (stage.endAtMs !== undefined) ends.push(stage.endAtMs);
    stage.groups.forEach((group) => {
      if (group.endAtMs !== undefined) ends.push(group.endAtMs);
      group.items.forEach((item) => {
        if (item.endAtMs !== undefined) ends.push(item.endAtMs);
      });
    });
  });
  groups.forEach((group) => {
    if (group.endAtMs !== undefined) ends.push(group.endAtMs);
    group.items.forEach((item) => {
      if (item.endAtMs !== undefined) ends.push(item.endAtMs);
    });
  });
  const finished = parseTime(trace.ingest_finished_at);
  if (finished !== undefined) ends.push(finished);
  return ends.length ? Math.max(...ends) : undefined;
};

/** Build the timeline view model from GET /knowledges/v1/{kb_id}/documents/{document_id}/trace. */
export const buildDocumentTrace = (trace: V1DocumentTrace): DocumentTrace => {
  const apiStages = trace.stages ?? [];
  const now = parseTime(trace.server_time) ?? Date.now();
  const origin = computeOrigin(trace);
  const postprocessStage = findStage(apiStages, 'postprocess');
  const postprocessGroups = buildGroups(trace, postprocessStage, now);
  const postprocessStatus = resolvePostprocessStatus(trace);

  const stages: TraceStage[] = STAGE_ORDER.map(({ code, id, nameKey }) => {
    const apiStage = findStage(apiStages, code);
    if (!apiStage) {
      return { id, code, nameKey, status: 'unrecorded', groups: [] };
    }
    const status = toRowStatus(apiStage.status);
    const span = resolveSpan(
      apiStage.started_at,
      apiStage.ended_at,
      apiStage.duration_ms,
      status === 'running' || status === 'retry_wait',
      now,
    );
    return {
      id,
      code,
      nameKey,
      status,
      ...span,
      durationMs: typeof apiStage.duration_ms === 'number' ? apiStage.duration_ms : undefined,
      attemptCount: apiStage.attempt_count,
      detailKey: apiStage.status === 'disabled' ? 'multimodalDisabled' : undefined,
      disabled: apiStage.status === 'disabled',
      groups: id === 'postprocess' ? postprocessGroups : [],
    };
  });

  const postprocess = stages.find((stage) => stage.id === 'postprocess');
  const postprocessFailed = isFailure(postprocess?.status)
    || isFailure(toRowStatus(postprocessStatus))
    || postprocessGroups.some((group) => isFailure(group.status))
    || postprocessGroups.some((group) => group.items.some((item) => isFailure(item.status)));

  const postprocessActive = isActiveStatus(postprocess?.status)
    || isActiveStatus(postprocessStatus)
    || Object.values(trace.postprocess_states ?? {}).some((status) => isActiveStatus(status))
    || postprocessGroups.some((group) => isActiveStatus(group.status))
    || postprocessGroups.some((group) => group.items.some((item) => isActiveStatus(item.status)));

  const ingestActive = trace.document_status === 'pending'
    || trace.document_status === 'processing'
    || trace.document_status === 'finalizing'
    || trace.task_status === 'reserved'
    || trace.task_status === 'dispatch_unknown'
    || trace.task_status === 'pending'
    || trace.task_status === 'active'
    || trace.task_status === 'retry_wait'
    || trace.status_detail === 'dispatch_reserved'
    || trace.status_detail === 'dispatch_unknown';

  const postprocessPartial = trace.postprocess_status === 'partial_failed'
    || postprocess?.status === 'partial_failed'
    || postprocessGroups.some((group) => group.status === 'partial_failed'
      || group.items.some((item) => item.status === 'partial_failed'));

  const { overall, row } = resolveOverall(
    trace,
    postprocessStatus,
    postprocessActive,
    postprocessFailed,
    postprocessPartial,
  );

  const issue = buildIssue(trace, postprocessStage, postprocessGroups);

  let failedCount = 0;
  stages.forEach((stage) => {
    if (stage.id !== 'postprocess' && isFailure(stage.status)) failedCount += 1;
  });
  if (postprocessGroups.length > 0) {
    postprocessGroups.forEach((group) => {
      if (group.items.length > 0) {
        failedCount += group.items.filter((item) => isFailure(item.status)).length;
      } else if (isFailure(group.status)) {
        failedCount += 1;
      }
    });
  } else if (isFailure(postprocess?.status)) {
    failedCount += 1;
  }

  const enabledCount = stages.filter((stage) => !stage.disabled && stage.status !== 'not_run').length;
  const completedCount = stages.filter((stage) => stage.status === 'completed').length;
  const hasStageRecords = stages.some((stage) => stage.status !== 'unrecorded');
  const defaultExpanded = postprocessFailed;
  const active = ingestActive || postprocessActive;
  const currentStage = STAGE_ORDER.find((item) => item.code === trace.current_stage);

  const totalMs = computeTotalMs(trace, origin);
  const endAtMs = computeEndAtMs(trace, origin, totalMs, stages, postprocessGroups);

  return {
    status: overall,
    rowStatus: row,
    stages,
    issue,
    active,
    totalMs,
    originAtMs: origin,
    endAtMs,
    enabledCount,
    completedCount,
    failedCount,
    hasStageRecords,
    defaultExpanded,
    currentStageKey: currentStage?.nameKey,
    documentStatus: trace.document_status,
    traceStatus: trace.trace_status,
    statusDetail: trace.status_detail,
    postprocessStatus,
    runId: trace.run_id ?? undefined,
    runSeq: trace.run_seq,
    revision: trace.revision,
  };
};

/** Whether the response is newer than the stored one: cross-round by run_seq, same-round by revision. */
export const isNewerTrace = (
  next: { run_id?: string | null; run_seq?: number; revision?: number },
  previous?: { run_id?: string | null; run_seq?: number; revision?: number } | null,
): boolean => {
  if (!previous) return true;
  const nextSeq = next.run_seq ?? 0;
  const prevSeq = previous.run_seq ?? 0;
  if (nextSeq !== prevSeq) return nextSeq > prevSeq;
  if (next.run_id && previous.run_id && next.run_id !== previous.run_id) return false;
  return (next.revision ?? 0) >= (previous.revision ?? 0);
};

interface ProcessingStateSignatureInput {
  run_id?: string | null;
  run_seq?: number;
  revision?: number;
  document_status?: DocumentStatus;
  current_stage?: string | null;
  status_detail?: string | null;
  postprocess_status?: ProcessingStageStatus;
  postprocess_states?: {
    wiki?: ProcessingStageStatus;
    faq?: ProcessingStageStatus;
    graph?: ProcessingStageStatus;
  };
}

/** Signature of the processing state shared by list items and Trace responses; a change means rows need reloading. */
export const getProcessingStateSignature = (state: ProcessingStateSignatureInput): string => [
  state.run_id ?? '',
  state.run_seq ?? '',
  state.revision ?? '',
  state.document_status ?? '',
  state.current_stage ?? '',
  state.status_detail ?? '',
  state.postprocess_status ?? '',
  JSON.stringify(state.postprocess_states ?? {}),
].join('|');

/** Format a duration in milliseconds following the prototype's compact style. */
export const formatTraceDuration = (value?: number): string => {
  if (value === undefined) return '—';
  if (value === 0) return '0s';
  if (value < 1000) return `${Math.round(value)}ms`;
  if (value < 60000) return `${(value / 1000).toFixed(2)}s`;
  return `${Math.floor(value / 60000)}m ${Number(((value % 60000) / 1000).toFixed(1))}s`;
};

/** Format an axis tick in whole seconds (no decimals), e.g. 0s, 22s, 1m 6s. */
export const formatTraceAxisDuration = (valueMs: number): string => {
  const totalSeconds = Math.round(valueMs / 1000);
  if (totalSeconds <= 0) return '0s';
  if (totalSeconds < 60) return `${totalSeconds}s`;
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return seconds === 0 ? `${minutes}m` : `${minutes}m ${seconds}s`;
};
