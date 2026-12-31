/** View-model types for the document processing Trace drawer. */
import type { DocumentStatus, DocumentTraceStatus, ProcessingStageStatus } from '@/views/KnowledgeBase/typesDocumentV1';

/** Status used by timeline rows, dots and bars (API `succeeded` normalized to `completed`). */
export type TraceRowStatus =
  | 'completed'
  | 'partial_failed'
  | 'failed'
  | 'running'
  | 'retry_wait'
  | 'pending'
  | 'cancelled'
  | 'skipped'
  | 'disabled'
  | 'not_run'
  | 'unrecorded';

/** Overall status shown in the header badge and total row. */
export type TraceOverallStatus =
  | TraceRowStatus
  | 'waiting_dispatch'
  | 'dispatch_unknown'
  | 'finalizing';

export type TraceStageId = 'parse' | 'chunk' | 'multimodal' | 'vector' | 'postprocess';

export type TraceOutputKey = 'wiki' | 'faq' | 'graph';

export interface TraceIssue {
  scope: 'processing' | 'postprocess';
  severity: 'failed' | 'partial_failed';
  /** i18n key under knowledgeBase.documentTrace.issue.* */
  titleKey: 'importTitle' | 'processingTitle' | 'postprocessTitle' | 'postprocessPartialTitle';
  code?: string;
  /** Raw message from the Trace response when available. */
  reason?: string;
  /** i18n key under knowledgeBase.documentTrace.issue.* used when no raw message is available. */
  reasonKey?: string;
  /** i18n key under knowledgeBase.documentTrace.issue.* */
  adviceKey: string;
}

export interface TraceOutputItem {
  id: string;
  title: string;
  /** Wiki page ID for wiki detail rows; used to jump to the corresponding Wiki page. */
  pageId?: string;
  status: TraceRowStatus;
  /** Absolute start timestamp (epoch ms) from the API; bars are positioned by timestamps. */
  startAtMs?: number;
  /** Absolute end timestamp (epoch ms); derived from ended_at, start + duration, or current time when running. */
  endAtMs?: number;
  durationMs?: number;
  /** FAQ batch questions (only succeeded batches return them). */
  questions: string[];
  /** Whether this row is an FAQ batch that shares one duration for all questions. */
  isBatch?: boolean;
  /** Whether this row represents the Wiki extraction & planning (wiki_map) step. */
  isWikiMap?: boolean;
  /** Optional i18n key under knowledgeBase.documentTrace.* appended to tooltip. */
  tooltipHintKey?: string;
}

export interface TraceOutputGroup {
  id: TraceOutputKey;
  tagKey: TraceOutputKey;
  nameKey: TraceOutputKey;
  status: TraceRowStatus;
  startAtMs?: number;
  endAtMs?: number;
  durationMs?: number;
  errorCode?: string;
  message?: string;
  /** Per-page Wiki tasks or per-batch FAQ tasks; empty means render one group row from the child state. */
  items: TraceOutputItem[];
}

export interface TraceStage {
  id: TraceStageId;
  code: string;
  /** i18n key under knowledgeBase.documentTrace.stages.* */
  nameKey: TraceStageId;
  status: TraceRowStatus;
  durationMs?: number;
  startAtMs?: number;
  endAtMs?: number;
  attemptCount?: number;
  /** i18n key under knowledgeBase.documentTrace.* */
  detailKey?: string;
  disabled?: boolean;
  /** Post-processing groups (only used by the postprocess stage). */
  groups: TraceOutputGroup[];
}

export interface DocumentTrace {
  status: TraceOverallStatus;
  /** Status used for CSS data attributes (`waiting_dispatch`/`dispatch_unknown`/`finalizing` map to row statuses). */
  rowStatus: TraceRowStatus;
  stages: TraceStage[];
  issue?: TraceIssue;
  /** Whether the drawer should keep polling (ingest or postprocess still running). */
  active: boolean;
  /** Total duration shown as text (total_duration_ms). */
  totalMs?: number;
  /** Plot origin for this run: the trace's started_at (epoch ms). */
  originAtMs?: number;
  /** Latest end across rows and origin + totalMs; used for the total bar and right alignment. */
  endAtMs?: number;
  enabledCount: number;
  completedCount: number;
  failedCount: number;
  hasStageRecords: boolean;
  /** Whether postprocess rows are expanded by default (postprocess failed or partially failed). */
  defaultExpanded: boolean;
  /** i18n key path for the current stage when available. */
  currentStageKey?: string;
  documentStatus: DocumentStatus;
  traceStatus: DocumentTraceStatus;
  statusDetail?: string | null;
  postprocessStatus?: ProcessingStageStatus;
  runId?: string | null;
  runSeq?: number;
  revision?: number;
}
