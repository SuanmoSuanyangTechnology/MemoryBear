import { useCallback, useEffect, useRef, useState } from 'react';
import { getDocumentTrace } from '@/api/knowledgeBaseDocument';
import type { DocumentTrace, V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';
import { inProgress, isInaccessible, isOlder, pendingPost, postprocessKey } from './processing';

const INTERVAL = 3000;
const LATE_READS = 2;

export function useTrace(kbId: string, row: V1DocumentsItem, onNewState: () => void) {
  const [trace, setTrace] = useState<DocumentTrace>();
  const [error, setError] = useState<'unavailable' | 'error' | 'stale'>();
  const [refreshing, setRefreshing] = useState(false);
  const [tick, setTick] = useState(0);
  const refresh = useCallback(() => setTick(n => n + 1), []);
  const previous = useRef<DocumentTrace>();
  const current = useRef(row.processing_state);
  const notify = useRef(onNewState);
  useEffect(() => {
    current.current = row.processing_state;
    notify.current = onNewState;
  }, [row.processing_state, onNewState]);

  useEffect(() => {
    let timer: number | undefined;
    let request: AbortController | undefined;
    let active = true;
    let late = 0;
    let failures = 0;
    function pause() {
      window.clearTimeout(timer);
      request?.abort();
    }

    async function read() {
      if (!active || document.hidden) return;
      const controller = new AbortController();
      request = controller;
      setRefreshing(true);
      try {
        const next = await getDocumentTrace(kbId, row.id, controller.signal);
        if (!active || controller.signal.aborted) return;
        if (isOlder(next, previous.current) || isOlder(next, current.current)) {
          if (inProgress(current.current) || late++ < LATE_READS) timer = window.setTimeout(read, INTERVAL);
          else setError(previous.current ? 'stale' : 'error');
          return;
        }
        failures = 0;
        previous.current = next;
        setTrace(next);
        setError(undefined);
        // Wiki 和 FAQ 来自业务回执，同一文档轮次和版本下也会推进。
        const changedPost = next.document_status === 'completed'
          && postprocessKey(next) !== postprocessKey(current.current);
        if (changedPost || (isOlder(current.current, next) && (!inProgress(current.current) || !inProgress(next)))) {
          notify.current();
        }
        if (inProgress(next) || pendingPost(next)) {
          late = 0;
          timer = window.setTimeout(read, INTERVAL);
        } else if (['syncing', 'partial'].includes(next.trace_status) && late++ < LATE_READS) {
          // 终态只补查两次，最后一次跨过服务端的明细同步宽限期。
          const wait = next.trace_status === 'syncing' && late === LATE_READS ? 60_000 : INTERVAL;
          timer = window.setTimeout(read, wait);
        }
      } catch (e) {
        if (!active || controller.signal.aborted) return;
        if (isInaccessible(e)) {
          previous.current = undefined;
          setTrace(undefined);
          setError('unavailable');
          return;
        }
        setError(previous.current ? 'stale' : 'error');
        if (++failures <= 2) timer = window.setTimeout(read, INTERVAL * failures);
      } finally {
        if (active && !controller.signal.aborted) setRefreshing(false);
      }
    }

    function visibilityChanged() {
      pause();
      if (!document.hidden) void read();
    }
    document.addEventListener('visibilitychange', visibilityChanged);
    void read();
    return () => {
      active = false;
      pause();
      document.removeEventListener('visibilitychange', visibilityChanged);
    };
  }, [kbId, row.id, tick]);

  return { trace, error, refreshing, refresh };
}
