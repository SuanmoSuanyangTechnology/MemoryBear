/** Knowledge base document v1 API types (mapping to "Design docs / API docs / Knowledge base docs") */

export type DocumentLayout = 'plain' | 'mineru' | 'textln';
export type DocumentChunkingMethod = 'default' | 'custom' | 'parent_child';
export type DocumentParentMode = 'paragraph' | 'full-doc';
export type DispatchStatus = 'submitted' | 'already_processing' | 'dispatch_failed' | 'dispatch_unknown';

export interface DocumentParsing {
  layout?: DocumentLayout;
  html4excel?: boolean;
  follow_hyperlinks?: boolean;
  extract_markdown_hyperlinks?: boolean;
  document_kind?: 'qa' | null;
}

export interface DocumentImageConfig {
  enabled?: boolean;
  mode?: 0 | 1 | 2;
  embedded_enabled?: boolean;
}

export interface DocumentChunkingParentWrite {
  mode?: DocumentParentMode;
  max_tokens?: number;
  delimiters?: string[];
}

export interface DocumentChunkingWrite {
  method?: DocumentChunkingMethod;
  max_tokens?: number;
  overlap_tokens?: number;
  delimiters?: string[];
  auto_keywords?: number;
  parent?: DocumentChunkingParentWrite;
}

export interface DocumentQaWrite {
  questions_per_chunk?: number;
  prompt?: string | null;
}

export interface DocumentMultimodalConfig {
  enabled?: boolean;
  vision_model_id?: string | null;
  audio_model_id?: string | null;
  video_model_id?: string | null;
}

/** Document config write structure; v1 only accepts these five groups */
export interface DocumentProcessingWrite {
  parsing?: DocumentParsing;
  image?: DocumentImageConfig;
  chunking?: DocumentChunkingWrite;
  qa?: DocumentQaWrite;
  multimodal?: DocumentMultimodalConfig;
}

export interface DocumentImageRead {
  enabled: boolean;
  mode: 0 | 1 | 2;
  embedded_enabled: boolean;
}

export interface DocumentChunkingParentRead {
  mode: DocumentParentMode;
  max_tokens: number;
  delimiters: string[];
}

export interface DocumentChunkingRead {
  method: DocumentChunkingMethod;
  max_tokens: number;
  overlap_tokens: number;
  delimiters: string[];
  auto_keywords: number;
  parent: DocumentChunkingParentRead;
}

export interface DocumentQaRead {
  questions_per_chunk: number;
  prompt: string | null;
}

export interface DocumentMultimodalRead {
  enabled: boolean;
  vision_model_id: string | null;
  audio_model_id: string | null;
  video_model_id: string | null;
}

export interface DocumentProcessingRead {
  parsing: DocumentParsing;
  image: DocumentImageRead;
  chunking: DocumentChunkingRead;
  qa: DocumentQaRead;
  multimodal: DocumentMultimodalRead;
}

export interface ProcessingError {
  code: string;
  message: string;
}

export type ProcessingDispatchResult =
  | { status: 'submitted'; task_id: string }
  | { status: 'already_processing'; task_id?: string }
  | { status: 'dispatch_failed'; error: ProcessingError }
  | { status: 'dispatch_unknown'; task_id?: string; error: ProcessingError };

export interface UploadAndParseData {
  file_id: string;
  document_id: string;
  file_saved: boolean;
  processing: ProcessingDispatchResult;
}

export interface RechunkData {
  document_id: string;
  processing: ProcessingDispatchResult;
}

export interface V1DocumentsItem {
  processing_state?: DocumentProcessingState | null;
  parent_id?: string;
  /**
   * Chunk Num, number of chunks; required.
   */
  chunk_num: number;
  /**
   * Created At, creation time, Unix timestamp in milliseconds; required.
   */
  created_at: number | null;
  /**
   * Created By, creator ID; determined by the auth context at creation; optional, when omitted the previous default or current value is kept.
   */
  created_by: null | string;
  /**
   * File Ext, file extension including the dot, e.g. .pdf; required.
   */
  file_ext: string;
  /**
   * File Id, file ID; must belong to the current knowledge base and be accessible; required.
   */
  file_id: string;
  /**
   * File Meta, file metadata; keys and values depend on the file type; required.
   */
  file_meta: { [key: string]: any };
  /**
   * File Name, file name including the extension; required.
   */
  file_name: string;
  /**
   * File Size, file size in bytes; required.
   */
  file_size: number;
  /**
   * Id, resource ID; required.
   */
  id: string;
  /**
   * Kb Id, knowledge base ID; required.
   */
  kb_id: string;
  /**
   * Parent Child Mode, whether this is a parent-child chunked document, derived from the effective config; optional, when omitted the previous default or current value is kept.
   */
  parent_child_mode: boolean;
  /**
   * Parser Id, parser identifier; keeps the existing value; required.
   */
  parser_id: string;
  /**
   * Process Begin At, processing start time, Unix timestamp in milliseconds; required.
   */
  process_begin_at: number | null;
  /**
   * Process Duration, processing duration in seconds; required.
   */
  process_duration: number;
  processing_configuration: DocumentProcessingRead;
  /**
   * Progress, processing progress; negative values indicate failure, the normal range follows the existing convention; required.
   */
  progress: number;
  /**
   * Progress Msg, processing progress message, may be empty; required.
   */
  progress_msg: null | string;
  /**
   * Run, parsing run flag: 0 not run/finished, 1 running, 2 cancel requested; combine with progress to determine the result.
   */
  run: number;
  /**
   * Status, document validity status: 0 invalid, 1 valid; legacy field, the v2 config PATCH does not accept this field.
   */
  status: number;
  /**
   * Updated At, update time, Unix timestamp in milliseconds; required.
   */
  updated_at: number | null;
  /**
   * Number of associated readable Wiki pages. Returned only when include_wiki_count=true on the admin side; 0 when there are no associated pages.
   */
  wiki_count?: number;
}

export interface V1DocumentCreate {
  kb_id: string;
  file_id: string;
  processing_configuration?: DocumentProcessingWrite;
}

export interface V1DocumentPatch {
  processing_configuration: DocumentProcessingWrite;
}

export interface V1DocumentListQuery {
  /**
   * Whether to sort in descending order.
   */
  desc?: boolean;
  /**
   * Comma-separated UUIDs; limits to the selected documents.
   */
  document_ids?: string;
  /**
   * Keyword, follows the existing search logic.
   */
  keywords?: string;
  /**
   * Sort field, e.g. name/file_name, created_at, updated_at; the original implementation resolves by model property without a hard-coded enum; when omitted no ORDER BY is added and the order is not guaranteed stable.
   */
  orderby?: string;
  /**
   * Page number, starting from 1.
   */
  page?: number;
  /**
   * Page size, up to 100.
   */
  pagesize?: number;
  /**
   * Parent folder ID; omit to not restrict folders.
   */
  parent_id?: string;
  /**
   * Whether to include the number of Wiki pages associated with each document. Defaults to false; wiki_count is returned only when true is passed on the admin side, 0 when there are no associated pages; the public API accepts but ignores this flag and does not return counts.
   */
  include_wiki_count?: boolean;
}

export interface V1DocumentPagination {
  page: number;
  pagesize: number;
  total: number;
  hasnext: boolean;
}

export interface V1DocumentListResponse {
  items: V1DocumentsItem[];
  page: V1DocumentPagination;
}

/** Chunk type: chunk, parent, child, source, qa */
export type V1ChunkType = 'chunk' | 'parent' | 'child' | 'source' | 'qa';
/** Chunk index status: pending, indexing, done, failed, not_required */
export type V1IndexStatus = 'pending' | 'indexing' | 'done' | 'failed' | 'not_required';

export interface V1ChunkMetadata {
  knowledge_id?: string;
  document_id?: string;
  sort_id?: number;
  status?: number;
  is_enabled?: boolean;
  chunk_type?: V1ChunkType | null;
  block_type?: string | null;
  parent_id?: string | null;
  source_chunk_id?: string | null;
  question?: string | null;
  answer?: string | null;
  asset_file_ids?: string[];
  vision_text?: string | null;
  heading?: string | null;
  /** Logical chunk id; same as chunk_id, use this value for the doc_id in the operation path */
  doc_id?: string;
  file_id?: string;
  file_name?: string;
  file_created_at?: number;
  score?: number | null;
}

/** v1 chunk object (items element of GET /chunks/v1/{kb_id}/{document_id}/chunks etc.) */
export interface V1ChunkItem {
  /** Logical chunk id; same as metadata.doc_id */
  chunk_id: string;
  knowledge_id?: string;
  document_id?: string;
  /** Raw content for editing; for Q&A chunks it is the question text, the answer is taken from answer */
  content?: string;
  sort_id?: number;
  status?: number;
  is_enabled?: boolean;
  chunk_type?: V1ChunkType | null;
  block_type?: string | null;
  parent_id?: string | null;
  source_chunk_id?: string | null;
  question?: string | null;
  answer?: string | null;
  asset_file_ids?: string[];
  vision_text?: string | null;
  heading?: string | null;
  index_status?: V1IndexStatus;
  /** Backward-compatible display content */
  page_content?: string;
  vector?: number[] | null;
  metadata?: V1ChunkMetadata;
  /** Child chunks; children do not nest further */
  children?: V1ChunkItem[] | null;
}

export interface V1ChunkListQuery {
  page?: number;
  pagesize?: number;
  keywords?: string;
}

export interface V1ChunkListResponse {
  items: V1ChunkItem[];
  page: {
    page: number;
    pagesize: number;
    total: number;
    has_next: boolean;
    hasnext: boolean;
  };
}

/** Delete chunk v1 response */
export interface V1ChunkDeleteResult {
  chunk_id: string;
  index_status: V1IndexStatus;
}

/** Whether this is a legacy Q&A document: parser_id=qa or processing_configuration.parsing.document_kind=qa */
export const isQaDocument = (doc?: V1DocumentsItem | null): boolean =>
  Boolean(doc && (doc.parser_id === 'qa' || doc.processing_configuration?.parsing?.document_kind === 'qa'));

/** Whether the document is still queued/parsing (exclude completed progress=1 and failed negative progress). */
export const isDocumentParsing = (doc?: Pick<V1DocumentsItem, 'progress' | 'run' | 'processing_state'> | null): boolean => {
  if (doc?.processing_state) {
    return ['pending', 'processing', 'finalizing'].includes(doc.processing_state.document_status);
  }
  if (!doc || doc.run === 2 || typeof doc.progress !== 'number') return false;
  if (doc.progress < 0 || doc.progress >= 1) return false;
  return doc.run === 1 || doc.progress > 0;
};

export type PostprocessPhase = 'wiki' | 'faq' | 'graph';
export type DocumentPhase = 'parse' | 'chunking' | 'multimodal' | 'indexing' | 'postprocess' | PostprocessPhase;
export type DocumentStageStatus = 'pending' | 'running' | 'retry_wait' | 'succeeded' | 'failed' | 'partial_failed'
  | 'cancelled' | 'skipped' | 'disabled' | 'not_run' | 'unrecorded';

export interface DocumentProcessingState {
  run_id: string;
  run_seq: number;
  revision: number;
  document_status: 'pending' | 'processing' | 'finalizing' | 'completed' | 'failed' | 'cancelled';
  current_stage: DocumentPhase | null;
  status_detail: string | null;
  postprocess_status: DocumentStageStatus;
  postprocess_states?: Partial<Record<PostprocessPhase, DocumentStageStatus>>;
}

export interface DocumentStage {
  code: DocumentPhase | 'wiki_map';
  status: DocumentStageStatus;
  started_at: string | null;
  ended_at: string | null;
  duration_ms: number | null;
  attempt_count: number;
  error_code: string | null;
  message: string | null;
  children: DocumentStage[];
}

export interface WikiPageTrace extends Pick<DocumentStage, 'status' | 'started_at' | 'ended_at' | 'duration_ms'> {
  page_id: string;
  title: string;
}

export interface FAQBatchTrace extends WikiPageTrace {
  job_id: string;
  questions: string[];
}

export interface TraceObservation {
  name: string;
  stage: string | null;
  attempt: number | null;
  model: string | null;
  duration_ms: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  failed: boolean;
}

export interface DocumentTrace {
  run_id: string | null;
  run_seq: number | null;
  revision: number | null;
  document_status: DocumentProcessingState['document_status'] | null;
  task_status: string | null;
  current_stage: DocumentPhase | null;
  status_detail: string | null;
  postprocess_status: DocumentStageStatus;
  postprocess_states?: DocumentProcessingState['postprocess_states'];
  postprocess_details?: { wiki_pages: WikiPageTrace[]; faq_batches: FAQBatchTrace[] };
  trace_status: 'available' | 'syncing' | 'partial' | 'unavailable' | 'disabled' | 'unrecorded';
  queued_at: string | null;
  started_at: string | null;
  ingest_finished_at: string | null;
  server_time: string;
  ingest_duration_ms: number | null;
  queue_duration_ms: number | null;
  total_duration_ms: number | null;
  error_code: string | null;
  stages: DocumentStage[];
  observations: TraceObservation[];
}
