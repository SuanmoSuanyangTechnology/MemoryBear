export interface QaConfig {
  index_mode: 'question_only' | 'question_answer';
  question_index_mode: 'combined' | 'separate';
}

export const defaultQaConfig: QaConfig = {
  index_mode: 'question_only',
  question_index_mode: 'separate',
};

// Selection returns the storage type QA. Management views use the public type qa.
export const isQaLibrary = (type?: string | null) => type === 'qa' || type === 'QA';

interface LibraryNode { type?: string; children?: LibraryNode[] }

export const includesQa = (item?: LibraryNode | null): boolean =>
  !!item && (isQaLibrary(item.type) || !!item.children?.some(includesQa));

export interface QaRebuild {
  task_id: string;
  status: 'pending' | 'running' | 'failed';
  target_config: QaConfig;
  target_embedding_id: string;
  error_message: string | null;
}

export interface QaContent {
  standard_question: string;
  standard_answer: string;
  similar_questions: string[];
  negative_questions: string[];
  is_enabled: boolean;
}

export interface QaEntry extends QaContent {
  id: string;
  kb_id: string;
  source: string;
  created_at: number;
  updated_at: number;
  row_version: number;
  content_revision: number;
  indexing: {
    status: 'pending' | 'indexing' | 'ready' | 'failed' | 'disabled';
    retryable: boolean;
    error_message: string | null;
  };
}

export interface QaFilter {
  keyword?: string;
  is_enabled?: boolean;
}

export interface QaList {
  items: QaEntry[];
  page: { page: number; pagesize: number; total: number; has_next: boolean };
  total_all: number;
  total_enabled: number;
  total_disabled: number;
}

export type ImportMode = 'append' | 'replace';
export interface ImportIssue { position: number; field: string; message: string }
export interface QaPreview {
  mode: ImportMode;
  preview_id: string | null;
  base_version: number;
  expires_at: number | null;
  total: number;
  valid_count: number;
  invalid_count: number;
  can_import: boolean;
  errors: ImportIssue[];
}
export interface ConfirmImport {
  mode: ImportMode;
  preview_id: string;
  base_version: number;
  idempotency_key: string;
}
export interface QaProgress {
  mode: ImportMode;
  task_id: string;
  status: 'pending' | 'running' | 'succeeded' | 'partially_succeeded' | 'failed';
  stage: 'queued' | 'validating' | 'indexing' | 'committing' | 'finished';
  total: number;
  processed: number;
  success_count: number;
  skipped_count: number;
  conflict_count: number;
  failed_count: number;
  errors: ImportIssue[];
  message: string;
}
