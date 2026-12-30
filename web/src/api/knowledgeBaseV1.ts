import type { KnowledgeModelOptions } from '@/views/KnowledgeBase/modelOptions';
import { request } from '@/utils/request';
import type {
  V1ConfigurationOptions,
  V1FolderCreate,
  V1FolderTreeData,
  V1KnowledgeCreate,
  V1QaCreate,
  V1KnowledgeListItem,
  V1KnowledgeListResponse,
  V1ListQuery,
  V1KnowledgePatch,
} from '@/views/KnowledgeBase/typesV1';
import type {
  V1ChunkDeleteResult,
  V1ChunkItem,
  V1ChunkListQuery,
  V1ChunkListResponse,
} from '@/views/KnowledgeBase/typesDocumentV1';

/** Query the knowledge base list (cards only, excluding Folder) */
export const getKnowledgeBaseListV1Url ='/knowledges/v1';
export const getKnowledgeBaseListV1 = (query?: V1ListQuery) =>
  request.get<V1KnowledgeListResponse>(getKnowledgeBaseListV1Url, { params: query });

// Query knowledge base selection options
export const getKnowledgeBaseSelectionV1Url ='/knowledges/v1/selection';
export const getKnowledgeBaseSelectionV1 = (query?: V1ListQuery) =>
  request.get<V1KnowledgeListResponse>(getKnowledgeBaseSelectionV1Url, query);

/** Get the knowledge base folder tree (normal browsing passes parent_id to return direct subdirectories; search passes keywords to return a pruned tree; the two are mutually exclusive) */
export const getKnowledgeBaseFolderTreeV1 = (
  params?: { parent_id?: string; keywords?: string },
) =>
  request.get<V1FolderTreeData>('/knowledges/v1/folder-tree', params);

/** Get knowledge base details */
export const getKnowledgeBaseDetailV1 = (id: string) =>
  request.get<V1KnowledgeListItem>(`/knowledges/v1/${id}`);

/** Create a knowledge base or directory */
export const createKnowledgeBaseV1 = (
  data: V1KnowledgeCreate | V1QaCreate | V1FolderCreate,
) => request.post<V1KnowledgeListItem>('/knowledges/v1', data);

/** Partially modify a knowledge base */
export const patchKnowledgeBaseV1 = (
  id: string,
  data: V1KnowledgePatch,
) => request.patch<V1KnowledgeListItem>(`/knowledges/v1/${id}`, data);

/** Get knowledge base configuration options (new-creation defaults, field definitions, combination restrictions, and space default models) */
export const getKnowledgeConfigurationOptions = () =>
  request.get<V1ConfigurationOptions>('/knowledges/v1/configuration-options');

/** Create a document chunk (v1) */
export const createDocumentChunkV1 = async (kb_id: string, document_id: string, data: any) => {
  const response = await request.post(`/chunks/v1/${kb_id}/${document_id}/chunk`, data);
  return response as any;
};

/** Update a document chunk (v1) */
export const updateDocumentChunkV1 = async (kb_id: string, document_id: string, doc_id: string, data: any) => {
  const response = await request.put(`/chunks/v1/${kb_id}/${document_id}/${doc_id}`, data);
  return response as any;
};

/** Query document chunk list (v1): GET /chunks/v1/{kb_id}/{document_id}/chunks */
export const getDocumentChunkListV1 = (kb_id: string, document_id: string, query?: V1ChunkListQuery) =>
  request.get<V1ChunkListResponse>(`/chunks/v1/${kb_id}/${document_id}/chunks`, query);

/** Get document chunk detail (v1): GET /chunks/v1/{kb_id}/{document_id}/{doc_id} */
export const getDocumentChunkDetailV1 = (kb_id: string, document_id: string, doc_id: string) =>
  request.get<V1ChunkItem>(`/chunks/v1/${kb_id}/${document_id}/${doc_id}`);

/** Delete document chunk (v1): DELETE /chunks/v1/{kb_id}/{document_id}/{doc_id} */
export const deleteDocumentChunkV1 = (kb_id: string, document_id: string, doc_id: string) =>
  request.delete<V1ChunkDeleteResult>(`/chunks/v1/${kb_id}/${document_id}/${doc_id}`);

/** Model configuration IDs grouped by knowledge base use, independent of workspace chat slots. */
export const getKnowledgeModelOptions = () =>
  request.get<KnowledgeModelOptions>('/models/knowledge-options');
