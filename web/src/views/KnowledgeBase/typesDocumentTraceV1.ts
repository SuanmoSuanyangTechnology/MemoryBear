/** Processing state, Trace, batch operation and knowledge-share status types for document v1 APIs. */

/** Stage / postprocess sub-item status enum shared by Trace stages, children and postprocess_states. */
export type ProcessingStageStatus =
  | 'pending'
  | 'running'
  | 'retry_wait'
  | 'succeeded'
  | 'failed'
  | 'partial_failed'
  | 'cancelled'
  | 'skipped'
  | 'disabled'
  | 'not_run'
  | 'unrecorded';

/** Document ingestion status. */
export type DocumentStatus = 'pending' | 'processing' | 'finalizing' | 'completed' | 'failed' | 'cancelled';

/** Source task status. */
export type DocumentTaskStatus =
  | 'reserved'
  | 'dispatch_unknown'
  | 'pending'
  | 'active'
  | 'retry_wait'
  | 'completed'
  | 'failed'
  | 'cancelled';

/** Trace observation availability status. */
export type DocumentTraceStatus = 'available' | 'syncing' | 'partial' | 'unavailable' | 'disabled' | 'unrecorded';

/** Known main stage codes; postprocess children use wiki/faq/graph. */
export type DocumentStageCode = 'parse' | 'chunking' | 'multimodal' | 'indexing' | 'postprocess';

/** Postprocess sub-item states. Missing keys or an empty object mean no record (do not infer success). */
export interface PostprocessStates {
  wiki?: ProcessingStageStatus;
  faq?: ProcessingStageStatus;
  graph?: ProcessingStageStatus;
}

/** Latest processing summary returned on document list items (nullable when there is no processing round). */
export interface ProcessingState {
  run_id?: string | null;
  run_seq?: number;
  revision?: number;
  document_status: DocumentStatus;
  current_stage: string | null;
  status_detail: string | null;
  postprocess_status?: ProcessingStageStatus;
  postprocess_states?: PostprocessStates;
}

/** Stage child returned under postprocess (wiki / faq / graph, and nested wiki_map). */
export interface TraceStageChild {
  code: string;
  status: ProcessingStageStatus;
  started_at: string | null;
  ended_at: string | null;
  duration_ms: number | null;
  attempt_count: number;
  error_code: string | null;
  message: string | null;
  children: TraceStageChild[];
}

/** Main stage entry in Trace response. */
export interface TraceStage {
  code: string;
  status: ProcessingStageStatus;
  started_at: string | null;
  ended_at: string | null;
  duration_ms: number | null;
  attempt_count: number;
  error_code: string | null;
  message: string | null;
  children: TraceStageChild[];
}

/** Model call observation summary (not shown in the drawer UI currently). */
export interface TraceObservation {
  name: string;
  model: string | null;
  stage: string | null;
  attempt: number | null;
  duration_ms: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  failed: boolean;
}

/** Per-page Wiki generation detail. */
export interface TraceWikiPageDetail {
  page_id: string;
  title: string;
  status: ProcessingStageStatus;
  started_at: string | null;
  ended_at: string | null;
  duration_ms: number | null;
}

/** Per-batch FAQ generation detail; questions only exist for succeeded batches. */
export interface TraceFaqBatchDetail {
  page_id: string;
  title: string;
  status: ProcessingStageStatus;
  started_at: string | null;
  ended_at: string | null;
  duration_ms: number | null;
  job_id: string;
  questions: string[];
}

export interface TracePostprocessDetails {
  wiki_pages: TraceWikiPageDetail[];
  faq_batches: TraceFaqBatchDetail[];
}

/** GET /knowledges/v1/{kb_id}/documents/{document_id}/trace response data. */
export interface V1DocumentTrace {
  run_id: string | null;
  run_seq: number;
  revision: number;
  task_status: DocumentTaskStatus;
  document_status: DocumentStatus;
  current_stage: string | null;
  status_detail: string | null;
  postprocess_status?: ProcessingStageStatus;
  postprocess_states?: PostprocessStates;
  trace_status: DocumentTraceStatus;
  server_time?: number | string;
  queued_at?: string | null;
  started_at?: string | null;
  ingest_finished_at?: string | null;
  queue_duration_ms?: number | null;
  ingest_duration_ms?: number | null;
  total_duration_ms?: number | null;
  error_code?: string | null;
  stages: TraceStage[];
  observations?: TraceObservation[];
  postprocess_details?: TracePostprocessDetails;
}

/** Batch document operation result (move/delete/rechunk). */
export interface V1DocumentBatchFailure {
  document_id: string;
  code: string;
  message: string;
}

export interface V1DocumentBatchResult {
  success_count: number;
  failure_count: number;
  failures: V1DocumentBatchFailure[];
}

export interface V1DocumentBatchDeleteBody {
  document_ids: string[];
}

export interface V1DocumentBatchMoveBody {
  document_ids: string[];
  parent_id: string;
}

/** Shared-file move failures etc. */
export type DocumentBatchFailureCode =
  | 'KB_DOCUMENT_SHARED_FILE'
  | 'KB_DOCUMENT_MOVE_FAILED'
  | 'KB_DOCUMENT_DELETE_FAILED'
  | 'KB_DOCUMENT_UNAVAILABLE'
  | 'KB_DOCUMENT_ALREADY_PROCESSING'
  | 'KB_TASK_DISPATCH_FAILED'
  | 'KB_TASK_DISPATCH_UNKNOWN'
  | 'KB_DOCUMENT_QA_RECHUNK_UNSUPPORTED'
  | 'KB_FILE_NOT_FOUND'
  | 'KB_FILE_STORAGE_KEY_MISSING';

/** PATCH /knowledgeshares/{target_kb_id}/status request body: 1 resume, 2 pause. */
export interface KnowledgeShareStatusBody {
  status: 1 | 2;
}

export interface KnowledgeShareStatusResult {
  target_kb_id: string;
  status: 1 | 2;
}
