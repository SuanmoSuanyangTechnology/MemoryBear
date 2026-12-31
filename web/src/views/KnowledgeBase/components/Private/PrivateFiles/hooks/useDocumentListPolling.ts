import { useCallback, useEffect, useRef } from 'react';
import type { Dispatch, MutableRefObject, SetStateAction } from 'react';
import axios from 'axios';

import { getDocumentListV1 } from '@/api/knowledgeBaseDocument';
import type { TableRef } from '@/components/Table';
import type { V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';
import { isInaccessibleError, isNewerTrace } from '../DocumentTrace/utils';
import {
  getDocumentProgressSignature,
  isIngestActive,
  isPostprocessActive,
} from '../documentStatus';

const INGEST_POLL_INTERVAL_MS = 1500;
const POSTPROCESS_POLL_INTERVAL_MS = 15000;
const MAX_BACKOFF_MS = 12000;
const POSTPROCESS_MAX_BACKOFF_MS = 60000;
/** Consecutive failed rounds before polling stops. */
const MAX_FAILURE_COUNT = 5;
const MAX_BATCH = 100;

const chunk = <T,>(items: T[], size: number): T[][] => {
  const result: T[][] = [];
  for (let index = 0; index < items.length; index += size) {
    result.push(items.slice(index, index + size));
  }
  return result;
};

const isEqualValue = (a: unknown, b: unknown): boolean => {
  if (Object.is(a, b)) return true;
  if (a && b && typeof a === 'object' && typeof b === 'object') {
    try {
      return JSON.stringify(a) === JSON.stringify(b);
    } catch {
      return false;
    }
  }
  return false;
};

/** Shallow row comparison used to skip no-op updates from polling responses. */
const isSameRow = (previous: V1DocumentsItem, next: V1DocumentsItem): boolean => {
  const prevKeys = Object.keys(previous) as Array<keyof V1DocumentsItem>;
  const nextKeys = Object.keys(next) as Array<keyof V1DocumentsItem>;
  if (prevKeys.length !== nextKeys.length) return false;
  return nextKeys.every((key) => isEqualValue(previous[key], next[key]));
};

interface UseDocumentListPollingOptions {
  kbId: string;
  enabled: boolean;
  tableRef: MutableRefObject<TableRef | null>;
  /** Current page rows; synced to a ref so merged updates do not restart polling. */
  rows: V1DocumentsItem[];
  /** Incremented by the table's `onLoad` on every fresh page/filter load to reset backoff. */
  pageVersion: number;
  setRows: Dispatch<SetStateAction<V1DocumentsItem[]>>;
}

/**
 * Poll active rows on the current page with `document_ids` (up to 100 per request, page=1, pagesize=group size).
 * Ingest-active rows poll every 1.5s with backoff when no progress is observed; completed rows whose
 * postprocess sub-items are still running poll at a lower frequency. Failed rounds raise the backoff and
 * polling stops after `MAX_FAILURE_COUNT` consecutive failures. Stops when no active rows remain.
 * Each next request is scheduled from the end of the previous round.
 */
const useDocumentListPolling = ({
  kbId,
  enabled,
  tableRef,
  rows,
  pageVersion,
  setRows,
}: UseDocumentListPollingOptions) => {
  const rowsRef = useRef<V1DocumentsItem[]>(rows);
  rowsRef.current = rows;
  const timerRef = useRef<number | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  /** Incremented on every effect run/cleanup so stale responses and timers from a previous run are ignored. */
  const epochRef = useRef(0);
  const idleRoundsRef = useRef(0);
  const failureCountRef = useRef(0);
  const signatureRef = useRef<Record<string, string>>({});
  const setRowsRef = useRef(setRows);
  setRowsRef.current = setRows;

  const clearTimer = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    abortRef.current?.abort();
    abortRef.current = null;
  }, []);

  const applyItems = useCallback((items: V1DocumentsItem[]) => {
    if (!items.length) return;
    const byId = new Map(items.map((item) => [item.id, item]));
    let changed = false;
    const next = rowsRef.current.map((row) => {
      const incoming = byId.get(row.id);
      if (!incoming) return row;
      // Ignore stale polling responses whose run_seq/revision is older than the current row.
      if (incoming.processing_state && row.processing_state
        && !isNewerTrace(incoming.processing_state, row.processing_state)) {
        return row;
      }
      const merged = { ...row, ...incoming };
      if (isSameRow(row, merged)) return row;
      changed = true;
      return merged;
    });
    if (!changed) return;
    rowsRef.current = next;
    setRowsRef.current(next);
    tableRef.current?.updateRows(next);
  }, [tableRef]);

  const tick = useCallback((epoch: number) => {
    timerRef.current = null;
    if (epoch !== epochRef.current) return;
    if (window.document.visibilityState === 'hidden') return;
    const currentRows = rowsRef.current;
    const ingestIds = currentRows.filter((row) => Boolean(row.id) && isIngestActive(row)).map((row) => row.id);
    const postprocessIds = currentRows
      .filter((row) => Boolean(row.id) && !isIngestActive(row) && isPostprocessActive(row))
      .map((row) => row.id);
    if (!ingestIds.length && !postprocessIds.length) return;

    const controller = new AbortController();
    abortRef.current = controller;
    const isStale = () => epoch !== epochRef.current || controller.signal.aborted;
    let roundFailed = false;
    let inaccessible = false;
    const requests: Array<Promise<void>> = [];
    const fetchIds = (ids: string[], trackProgress: boolean) => {
      chunk(ids, MAX_BATCH).forEach((group) => {
        requests.push(getDocumentListV1(kbId, {
          document_ids: group.join(','),
          page: 1,
          pagesize: group.length,
        }, controller.signal).then((res) => {
          if (isStale()) return;
          const items = Array.isArray(res?.items) ? res.items : [];
          applyItems(items);
          if (!trackProgress) return;
          let progressed = false;
          items.forEach((item) => {
            const signature = getDocumentProgressSignature(item);
            if (signatureRef.current[item.id] !== signature) {
              signatureRef.current[item.id] = signature;
              progressed = true;
            }
          });
          idleRoundsRef.current = progressed ? 0 : idleRoundsRef.current + 1;
        }).catch((error) => {
          if (isStale() || axios.isCancel(error)) return;
          if (isInaccessibleError(error)) {
            inaccessible = true;
            return;
          }
          roundFailed = true;
        }));
      });
    };
    fetchIds(ingestIds, true);
    fetchIds(postprocessIds, false);

    Promise.all(requests).finally(() => {
      if (isStale() || inaccessible) return;
      failureCountRef.current = roundFailed ? failureCountRef.current + 1 : 0;
      if (failureCountRef.current >= MAX_FAILURE_COUNT) return;
      const hasActive = rowsRef.current.some((row) => Boolean(row.id) && (isIngestActive(row) || isPostprocessActive(row)));
      if (!hasActive) return;
      const postprocessOnly = ingestIds.length === 0;
      const baseDelay = postprocessOnly ? POSTPROCESS_POLL_INTERVAL_MS : INGEST_POLL_INTERVAL_MS;
      const maxDelay = postprocessOnly ? POSTPROCESS_MAX_BACKOFF_MS : MAX_BACKOFF_MS;
      const rounds = postprocessOnly
        ? failureCountRef.current
        : Math.max(idleRoundsRef.current, failureCountRef.current);
      const delay = Math.min(baseDelay * 2 ** Math.min(rounds, 4), maxDelay);
      timerRef.current = window.setTimeout(() => tick(epoch), delay);
    });
  }, [applyItems, kbId]);

  // Restart only on a fresh page/filter load (pageVersion) or enablement change, not on merged row updates.
  useEffect(() => {
    const epoch = ++epochRef.current;
    clearTimer();
    idleRoundsRef.current = 0;
    failureCountRef.current = 0;
    signatureRef.current = {};
    if (!enabled || !kbId) return undefined;
    const scheduleIfActive = (immediate = false) => {
      const hasActive = rowsRef.current.some((row) => Boolean(row.id) && (isIngestActive(row) || isPostprocessActive(row)));
      if (hasActive) {
        timerRef.current = window.setTimeout(() => tick(epoch), immediate ? 0 : INGEST_POLL_INTERVAL_MS);
      }
    };
    const handleVisibility = () => {
      clearTimer();
      if (window.document.visibilityState === 'visible') {
        scheduleIfActive(true);
      }
    };
    window.document.addEventListener('visibilitychange', handleVisibility);
    scheduleIfActive(false);
    return () => {
      epochRef.current += 1;
      clearTimer();
      window.document.removeEventListener('visibilitychange', handleVisibility);
    };
  }, [clearTimer, enabled, kbId, pageVersion, tick]);

  const resetPolling = useCallback(() => {
    idleRoundsRef.current = 0;
    failureCountRef.current = 0;
    signatureRef.current = {};
  }, []);

  return { resetPolling };
};

export default useDocumentListPolling;
