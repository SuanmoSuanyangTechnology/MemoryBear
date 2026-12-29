import type { TFunction } from 'i18next';
import { isAxiosError } from 'axios';
import type { DocumentProcessingState, DocumentTrace, PostprocessPhase, V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';

type State = DocumentProcessingState | DocumentTrace;
export const inProgress = (state?: State | null) =>
  ['pending', 'processing', 'finalizing'].includes(state?.document_status ?? '');

export const pendingPost = (state?: State | null) =>
  state?.document_status === 'completed' && ['pending', 'running', 'retry_wait'].includes(state.postprocess_status);

export const pendingWiki = (state?: State | null) =>
  pendingPost(state) && (!state?.postprocess_states || ['pending', 'running', 'retry_wait'].includes(state.postprocess_states.wiki ?? ''));

const phases: PostprocessPhase[] = ['wiki', 'faq', 'graph'];

export function postprocessKey(state?: State | null) {
  return [state?.postprocess_status, ...phases.map(code => state?.postprocess_states?.[code])].join('|');
}

function postLabel(state: State) {
  // 同一轮并行执行时，先展示整体失败的子阶段，部分失败单独标记。
  for (const status of ['failed', 'partial_failed', 'running', 'retry_wait', 'pending']) {
    const phase = phases.find(code => state.postprocess_states?.[code] === status);
    if (phase) return { phase, status };
  }
  const phase = phases.find(code => state.status_detail === code + '_failed');
  if (phase) return { phase, status: 'failed' };
}

export const isOlder = (next?: State | null, current?: State | null) => {
  if (!current?.run_id) return false;
  if (!next?.run_id) return true;
  if (next.run_seq !== current.run_seq) return Number(next.run_seq) < Number(current.run_seq);
  return next.run_id !== current.run_id || Number(next.revision) < Number(current.revision);
};

type Tone = 'success' | 'warning' | 'error' | 'default';
const dots = {
  success: 'rb:bg-[#369F21]', warning: 'rb:bg-[#FF8A4C]', error: 'rb:bg-[#FF5D34]', default: 'rb:bg-[#155EEF]',
};

export function documentStatus(t: TFunction, doc: V1DocumentsItem, state: State | null | undefined = doc.processing_state) {
  const label = (status: Tone, key: string) => ({
    status, text: t(`knowledgeBase.${key}`), dotClass: dots[status],
  });
  if (!state?.document_status) {
    if (doc.run === 2) return label('warning', 'trace.status.cancelled');
    if (doc.run === 0 && doc.progress < 0) return label('error', 'failed');
    if (doc.progress === 1) return label('success', 'completed');
    if (doc.progress === 0 && doc.run !== 1) return label('warning', 'pending');
    return label('default', 'processing');
  }
  const { document_status, status_detail, current_stage } = state;
  if (document_status === 'completed') {
    const post = postLabel(state);
    if (post) {
      const warn = ['failed', 'partial_failed'].includes(post.status);
      return label(warn ? 'warning' : 'default', `trace.post.${post.phase}.${post.status}`);
    }
    if (pendingPost(state)) return label('default', 'trace.active.postprocess');
    if (['failed', 'partial_failed'].includes(state.postprocess_status)) return label('warning', 'trace.postFailed');
    return label('success', 'completed');
  }
  if (document_status === 'cancelled') return label('warning', 'trace.status.cancelled');
  if (document_status === 'failed') {
    return label('error', current_stage ? `trace.failure.${current_stage}` : 'trace.dispatchFailed');
  }
  if (status_detail === 'dispatch_unknown') return label('warning', 'trace.dispatchUnknown');
  if (status_detail === 'dispatch_reserved') return label('warning', 'trace.dispatchReserved');
  if (status_detail === 'retry_wait') {
    return label('warning', current_stage === 'indexing' ? 'trace.indexRetry' : 'trace.status.retry_wait');
  }
  if (document_status === 'pending') return label('warning', 'pending');
  if (document_status === 'finalizing') return label('default', status_detail === 'embedding' ? 'trace.embedding' : 'trace.building');
  return label('default', current_stage ? `trace.active.${current_stage}` : 'processing');
}

// 资源删除、撤权后不再展示任何已取回的详情。旧管理端的资源不存在使用 HTTP 400。
export function isInaccessible(error: unknown) {
  const status = isAxiosError(error) ? error.response?.status : undefined;
  const code = isAxiosError(error) ? error.response?.data?.code : (error as { code?: number })?.code;
  return status === 401 || status === 403 || status === 404 || [3001, 4004, 4005].includes(code);
}
