/** Knowledge base document v1 API wrapper (admin-side paths uniformly carry the /api prefix, provided by request's baseURL) */
import type { AxiosProgressEvent, AxiosRequestConfig } from 'axios';

import { request } from '@/utils/request';
import type {
  DocumentProcessingWrite,
  RechunkData,
  UploadAndParseData,
  V1DocumentBatchDeleteBody,
  V1DocumentBatchMoveBody,
  V1DocumentBatchResult,
  V1DocumentCreate,
  V1DocumentListQuery,
  V1DocumentListResponse,
  V1DocumentPatch,
  V1DocumentTrace,
  V1DocumentsItem,
} from '@/views/KnowledgeBase/typesDocumentV1';

interface UploadAndParseOptions {
  onUploadProgress?: (event: AxiosProgressEvent) => void;
  signal?: AbortSignal;
}

/** Single-file multipart; the configuration is submitted as a JSON string along with the form */
export const uploadAndParseDocument = (
  file: File,
  kbId: string,
  parentId: string,
  processingConfiguration: DocumentProcessingWrite,
  options?: UploadAndParseOptions,
) => {
  const formData = new FormData();
  formData.append('file', file);
  formData.append(
    'processing_configuration',
    new Blob([JSON.stringify(processingConfiguration)], { type: 'application/json' }),
  );
  return request.uploadFile<UploadAndParseData>('/files/v1/upload-and-parse', formData, {
    params: { kb_id: kbId, parent_id: parentId },
    ...options,
  });
};

/** Create a document from an existing file without automatically dispatching parsing */
export const createDocumentWithFile = (data: V1DocumentCreate) =>
  request.post<V1DocumentsItem>('/documents/v1', data);

// 轮询错误由页面退避或抽屉内提示，避免每轮堆叠全局消息。
const pollConfig = (signal: AbortSignal): AxiosRequestConfig & { backgroundPoll: true } => ({
  signal, backgroundPoll: true, timeout: 15000,
});

/** Document paginated list, without the full processing configuration */
export const getDocumentListV1Url = (kbId: string) => `/knowledges/v1/${kbId}/documents`;
export const getDocumentListV1 = (kbId: string, query?: V1DocumentListQuery, signal?: AbortSignal) =>
  request.get<V1DocumentListResponse>(getDocumentListV1Url(kbId), query, signal ? pollConfig(signal) : undefined);

/** Document detail, including the processing configuration */
export const getDocumentDetailV1 = (id: string) =>
  request.get<V1DocumentsItem>(`/documents/v1/${id}`);

/** Partially modify the processing configuration or enable/disable status (mutually exclusive fields) */
export const patchDocumentConfiguration = (id: string, data: V1DocumentPatch) =>
  request.patch<V1DocumentsItem>(`/documents/v1/${id}`, data);

/** Enable or disable a document without reparsing; disabling removes it from retrieval. */
export const patchDocumentStatusV1 = (id: string, status: 0 | 1) =>
  request.patch<V1DocumentsItem>(`/documents/v1/${id}`, { status });

/** Re-chunk by the current configuration; does not accept any request body */
export const rechunkDocumentV1 = (id: string) =>
  request.post<RechunkData>(`/documents/v1/${id}/rechunk`);

/** Document processing Trace; document_id is the list item id (UUID), not file_id. */
export const getDocumentTraceV1 = (kbId: string, documentId: string, signal?: AbortSignal) =>
  request.get<V1DocumentTrace>(
    `/knowledges/v1/${kbId}/documents/${documentId}/trace`,
    undefined,
    signal ? pollConfig(signal) : { backgroundPoll: true, timeout: 15000 } as AxiosRequestConfig,
  );

/** Batch move documents into a target folder (root uses kb_id as parent_id). */
export const batchMoveDocumentsV1 = (kbId: string, data: V1DocumentBatchMoveBody) =>
  request.post<V1DocumentBatchResult>(`/knowledges/v1/${kbId}/documents/batch/move`, data);

/** Batch delete documents; success only means the cleanup task was registered asynchronously. */
export const batchDeleteDocumentsV1 = (kbId: string, data: V1DocumentBatchDeleteBody) =>
  request.post<V1DocumentBatchResult>(`/knowledges/v1/${kbId}/documents/batch/delete`, data);

/** Batch reparse documents with each document's saved configuration. */
export const batchRechunkDocumentsV1 = (kbId: string, data: V1DocumentBatchDeleteBody) =>
  request.post<V1DocumentBatchResult>(`/knowledges/v1/${kbId}/documents/batch/rechunk`, data);
