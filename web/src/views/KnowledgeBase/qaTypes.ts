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
export interface ImportIssue { position: number; question?: string; field: string; message: string }
export interface QaImportItem extends Omit<QaContent, 'is_enabled'> {
  source_position: number;
}
export interface QaImportRequest {
  mode: ImportMode;
  file_name: string;
  items: QaImportItem[];
  idempotency_key: string;
}
export interface QaActiveTask {
  task_id: string | null;
  is_reembedding: boolean;
}
interface TaskProgress {
  task_id: string;
  total: number;
  processed: number;
}
export interface ReembeddingProgress extends TaskProgress {
  is_reembedding: true;
  status: 'pending' | 'running' | 'succeeded' | 'failed';
  message: string | null;
}
export interface ImportProgress extends TaskProgress {
  is_reembedding: false;
  mode: ImportMode;
  status: 'pending' | 'running' | 'succeeded' | 'partially_succeeded' | 'failed';
  stage: 'queued' | 'indexing' | 'committing' | 'finished';
  success_count: number;
  skipped_count: number;
  conflict_count: number;
  failed_count: number;
  errors: ImportIssue[];
  message: string;
}
export type QaProgress = ImportProgress | ReembeddingProgress;
