import { request } from '@/utils/request';
import type {
  QaActiveTask, QaContent, QaEntry, QaFilter, QaImportRequest, QaList, QaProgress,
} from '@/views/KnowledgeBase/qaTypes';

const base = (kb: string) => `/knowledges/${kb}/qa-entries`;

export const getQaEntries = (kb: string, query: QaFilter & { page: number; pagesize: number }, signal: AbortSignal) =>
  request.get<QaList>(base(kb), { ...query }, { signal });

export const getQaEntry = (kb: string, id: string, signal?: AbortSignal) =>
  request.get<QaEntry>(`${base(kb)}/${id}`, {}, { signal });

export const createQaEntry = (kb: string, data: QaContent) =>
  request.post<QaEntry>(base(kb), data);

export const updateQaEntry = (kb: string, id: string, data: Partial<QaContent>) =>
  request.patch<QaEntry>(`${base(kb)}/${id}`, data);

export const setQaEnabled = (kb: string, entry: QaEntry) =>
  request.patch<QaEntry>(`${base(kb)}/${entry.id}/enabled`, { is_enabled: !entry.is_enabled });

export const deleteQaEntry = (kb: string, entry: QaEntry) =>
  request.delete<{ id: string; deleted: true }>(`${base(kb)}/${entry.id}`);

export const submitQaImport = (kb: string, data: QaImportRequest) =>
  request.post<{ task_id: string; status: QaProgress['status'] }>(`${base(kb)}/import`, data, { timeout: 120_000 });

export const getActiveQaImport = (kb: string, signal?: AbortSignal) =>
  request.get<QaActiveTask>(`${base(kb)}/import`, {}, { signal });

export const getQaProgress = (kb: string, task: string, signal: AbortSignal) =>
  request.get<QaProgress>(`${base(kb)}/import/${task}`, {}, { signal });

export const saveDownload = (file: Blob, name: string) => {
  const link = document.createElement('a');
  const url = URL.createObjectURL(file);
  link.href = url;
  link.download = name;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
};

export const exportQaEntries = async (kb: string, name: string, filter: QaFilter = {}) => {
  const { data } = await request.getBlobResponse(`${base(kb)}/export`, {
    params: filter, timeout: 120_000,
  });
  saveDownload(data, `${name}.csv`);
};
