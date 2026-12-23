import { request } from '@/utils/request';
import type {
  ConfirmImport, ImportMode, QaContent, QaEntry, QaFilter, QaList, QaPreview, QaProgress,
} from '@/views/KnowledgeBase/qaTypes';

const base = (kb: string) => `/knowledges/${kb}/qa-entries`;

export const getQaEntries = (kb: string, query: QaFilter & { page: number; pagesize: number }, signal: AbortSignal) =>
  request.get<QaList>(base(kb), { ...query }, { signal });

export const getQaEntry = (kb: string, id: string, signal?: AbortSignal) =>
  request.get<QaEntry>(`${base(kb)}/${id}`, {}, { signal });

export const createQaEntry = (kb: string, data: QaContent) =>
  request.post<QaEntry>(base(kb), data);

export const updateQaEntry = (kb: string, entry: QaEntry, data: QaContent) =>
  request.patch<QaEntry>(`${base(kb)}/${entry.id}`, {
    ...data, expected_row_version: entry.row_version,
  });

export const setQaEnabled = (kb: string, entry: QaEntry) =>
  request.patch<QaEntry>(`${base(kb)}/${entry.id}/enabled`, {
    expected_row_version: entry.row_version, is_enabled: !entry.is_enabled,
  });

export const retryQaIndex = (kb: string, entry: QaEntry) =>
  request.post<QaEntry>(`${base(kb)}/${entry.id}/index/retry`, {
    expected_row_version: entry.row_version,
  });

export const deleteQaEntry = (kb: string, entry: QaEntry) =>
  request.delete<{ id: string; deleted: true }>(`${base(kb)}/${entry.id}`, {
    params: { expected_row_version: entry.row_version },
  });

export const previewQaImport = (kb: string, file: File, mode: ImportMode, signal: AbortSignal) => {
  const form = new FormData();
  form.append('mode', mode);
  form.append('file', file);
  return request.uploadFile<QaPreview>(`${base(kb)}/import/preview`, form, { signal, timeout: 120_000 });
};

export const submitQaImport = (kb: string, data: ConfirmImport) =>
  request.post<{ task_id: string; status: 'pending' }>(`${base(kb)}/import`, data);

export const getActiveQaImport = (kb: string, signal?: AbortSignal) =>
  request.get<{ task_id: string | null }>(`${base(kb)}/import`, {}, { signal });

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
