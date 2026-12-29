import { useCallback, useEffect, useRef, useState } from 'react';
import { getDocumentListV1 } from '@/api/knowledgeBaseDocument';
import type { ProcessingDispatchResult, V1DocumentListResponse, V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';
import { inProgress, isInaccessible, isOlder, pendingPost, postprocessKey } from './processing';

const REFRESH_MS = 1500;
const MAX_BACKOFF_MS = 15000;
const PAGE_LIMIT = 100;
const LEGACY_CHECKS = 5;

type Row = V1DocumentsItem;
type Watch = { checks: number; previous?: string; revision?: number; submitted?: 'submitted' | 'dispatch_unknown' };

function hasAdvanced(row: Row, watch: Watch) {
  const state = row.processing_state;
  return state && (state.run_id !== watch.previous || state.revision > (watch.revision ?? 0));
}

function progressKey(row: Row) {
  const s = row.processing_state;
  return [s?.run_seq, s?.revision, s?.document_status, s?.current_stage, s?.status_detail,
    postprocessKey(s), row.run, row.progress, row.chunk_num, row.wiki_count].join('|');
}

export function useProcessingRows(kbId: string, query: object) {
  const [rows, setRows] = useState<Map<string, Row>>(() => new Map());
  const [page, setPage] = useState(0);
  const watches = useRef(new Map<string, Watch>());
  const current = useRef(new Map<string, Row>());
  const cancel = useRef<() => void>(() => {});
  const pending = useRef(new Set<string>());

  const reset = useCallback(() => {
    cancel.current();
    watches.current.clear();
    pending.current.clear();
    current.current = new Map();
    setRows(current.current);
    setPage(n => n + 1);
  }, []);

  useEffect(() => {
    reset();
    return () => cancel.current();
  }, [kbId, query, reset]);

  const onLoad = useCallback(({ items }: V1DocumentListResponse) => {
    cancel.current();
    const next = new Map<string, Row>();
    for (const item of items) {
      const prev = current.current.get(item.id);
      const watch = watches.current.get(item.id);
      const keep = prev && item.processing_state && isOlder(item.processing_state, prev.processing_state);
      next.set(item.id, keep ? prev : item);
      if (watch && hasAdvanced(item, watch)) {
        watches.current.delete(item.id);
      }
    }
    for (const id of watches.current.keys()) {
      if (!next.has(id)) {
        watches.current.delete(id);
        pending.current.delete(id);
      }
    }
    current.current = next;
    setRows(next);
    setPage(n => n + 1);
  }, []);

  const refreshRow = useCallback((id: string, result?: ProcessingDispatchResult) => {
    const row = current.current.get(id);
    if (!row) return;
    cancel.current();
    watches.current.set(id, {
      previous: row.processing_state?.run_id,
      revision: row.processing_state?.revision,
      submitted: result?.status === 'submitted' || result?.status === 'dispatch_unknown' ? result.status : undefined,
      checks: LEGACY_CHECKS,
    });
    pending.current.add(id);
    setPage(n => n + 1);
  }, []);

  useEffect(() => {
    let timer: number | undefined;
    let request: AbortController | undefined;
    let delay = REFRESH_MS;
    let disposed = false;
    const remaining = new Map<string, number>();
    function clear() {
      window.clearTimeout(timer);
      request?.abort();
    }
    cancel.current = () => { disposed = true; clear(); };

    function watched(row: Row) {
      if (pending.current.has(row.id) || watches.current.has(row.id)) return true;
      if (row.processing_state) return inProgress(row.processing_state) || pendingPost(row.processing_state);
      return row.run === 1 && (remaining.get(row.id) ?? LEGACY_CHECKS) > 0;
    }

    function schedule(now = false) {
      if (disposed || document.hidden) return;
      const active = [...current.current.values()].filter(watched);
      if (!active.length) return;
      const onlyPost = active.every(row => pendingPost(row.processing_state) && !watches.current.has(row.id));
      timer = window.setTimeout(poll, now ? 0 : onlyPost ? Math.max(6000, delay) : delay);
    }

    async function poll() {
      if (disposed || document.hidden) return;
      const controller = new AbortController();
      request = controller;
      const ids = [...current.current.values()].filter(watched).map(r => r.id);
      let changed = false;
      try {
        for (let i = 0; i < ids.length; i += PAGE_LIMIT) {
          const group = ids.slice(i, i + PAGE_LIMIT);
          const { items } = await getDocumentListV1(kbId, {
            document_ids: group.join(','), page: 1, pagesize: group.length, include_wiki_count: true,
          }, controller.signal);
          if (disposed || controller.signal.aborted) return;
          const incoming = new Map(items.map(row => [row.id, row]));
          const next = new Map(current.current);
          for (const id of group) {
            const row = incoming.get(id);
            const previous = next.get(id);
            const watch = watches.current.get(id);
            pending.current.delete(id);
            if (!previous) continue;
            if (!row) {
              next.delete(id);
              watches.current.delete(id);
              changed = true;
              continue;
            }
            if (watch) {
              const waiting = watch.submitted && !hasAdvanced(row, watch);
              if (waiting && --watch.checks > 0) continue;
              watches.current.delete(id);
              changed = true;
            }
            if (!row.processing_state) remaining.set(id, (remaining.get(id) ?? LEGACY_CHECKS) - 1);
            if (row.processing_state && isOlder(row.processing_state, previous.processing_state)) continue;
            if (progressKey(row) !== progressKey(previous)) {
              next.set(id, row);
              changed = true;
            }
          }
          if (changed) {
            current.current = next;
            setRows(next);
          }
        }
      } catch (error) {
        if (disposed || controller.signal.aborted) return;
        if (isInaccessible(error)) {
          reset();
          return;
        }
        // 临时网络错误保留最后一次确认的行，按退避间隔重查。
      } finally {
        if (!disposed && !controller.signal.aborted) {
          delay = changed ? REFRESH_MS : Math.min(MAX_BACKOFF_MS, Math.ceil(delay * 1.5));
          schedule();
        }
      }
    }
    function visibilityChanged() {
      clear();
      if (!document.hidden) schedule(true);
    }
    document.addEventListener('visibilitychange', visibilityChanged);
    schedule(pending.current.size > 0);
    return () => {
      disposed = true;
      clear();
      document.removeEventListener('visibilitychange', visibilityChanged);
    };
  }, [kbId, page, reset]);

  return { rows, onLoad, refreshRow, onDispatch: refreshRow, reset, awaiting: (id: string) => watches.current.get(id)?.submitted };
}
