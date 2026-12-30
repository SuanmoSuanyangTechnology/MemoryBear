import { useCallback, useEffect, useRef } from 'react';
import type { Dispatch, MutableRefObject, SetStateAction } from 'react';

import { getDocumentListV1 } from '@/api/knowledgeBaseDocument';
import type { TableRef } from '@/components/Table';
import type { V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';
import {
  getDocumentProgressSignature,
  isIngestActive,
  isPostprocessActive,
} from '../documentStatus';

const INGEST_POLL_INTERVAL_MS = 1500;
const POSTPROCESS_POLL_INTERVAL_MS = 15000;
const MAX_BACKOFF_MS = 12000;
const MAX_BATCH = 100;

const chunk = <T,>(items: T[], size: number): T[][] => {
  const result: T[][] = [];
  for (let index = 0; index < items.length; index += size) {
    result.push(items.slice(index, index + size));
  }
  return result;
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
 * postprocess sub-items are still running poll at a lower frequency. Stops when no active rows remain.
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
  const cancelledRef = useRef(false);
  const idleRoundsRef = useRef(0);
  const signatureRef = useRef<Record<string, string>>({});
  const setRowsRef = useRef(setRows);
  setRowsRef.current = setRows;

  const clearTimer = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const applyItems = useCallback((items: V1DocumentsItem[]) => {
    if (!items.length) return;
    const byId = new Map(items.map((item) => [item.id, item]));
    const next = rowsRef.current.map((row) => {
      const incoming = byId.get(row.id);
      return incoming ? { ...row, ...incoming } : row;
    });
    rowsRef.current = next;
    setRowsRef.current(next);
    tableRef.current?.updateRows(next);
  }, [tableRef]);

  const tick = useCallback(() => {
    timerRef.current = null;
    if (cancelledRef.current) return;
    if (window.document.visibilityState === 'hidden') {
      timerRef.current = window.setTimeout(tick, INGEST_POLL_INTERVAL_MS);
      return;
    }
    const currentRows = rowsRef.current;
    const ingestIds = currentRows.filter((row) => Boolean(row.id) && isIngestActive(row)).map((row) => row.id);
    const postprocessIds = currentRows
      .filter((row) => Boolean(row.id) && !isIngestActive(row) && isPostprocessActive(row))
      .map((row) => row.id);
    if (!ingestIds.length && !postprocessIds.length) return;

    const requests: Array<Promise<void>> = [];
    const fetchIds = (ids: string[], trackProgress: boolean) => {
      chunk(ids, MAX_BATCH).forEach((group) => {
        requests.push(getDocumentListV1(kbId, {
          document_ids: group.join(','),
          page: 1,
          pagesize: group.length,
        }).then((res) => {
          if (cancelledRef.current) return;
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
        }).catch(() => undefined));
      });
    };
    fetchIds(ingestIds, true);
    fetchIds(postprocessIds, false);

    Promise.all(requests).finally(() => {
      if (cancelledRef.current) return;
      const hasActive = rowsRef.current.some((row) => Boolean(row.id) && (isIngestActive(row) || isPostprocessActive(row)));
      if (!hasActive) return;
      if (ingestIds.length === 0) {
        timerRef.current = window.setTimeout(tick, POSTPROCESS_POLL_INTERVAL_MS);
        return;
      }
      const backoff = Math.min(INGEST_POLL_INTERVAL_MS * 2 ** Math.min(idleRoundsRef.current, 4), MAX_BACKOFF_MS);
      timerRef.current = window.setTimeout(tick, backoff);
    });
  }, [applyItems, kbId]);

  // Restart only on a fresh page/filter load (pageVersion) or enablement change, not on merged row updates.
  useEffect(() => {
    if (!enabled || !kbId) return undefined;
    cancelledRef.current = false;
    idleRoundsRef.current = 0;
    signatureRef.current = {};
    clearTimer();
    const hasActive = rowsRef.current.some((row) => Boolean(row.id) && (isIngestActive(row) || isPostprocessActive(row)));
    if (hasActive) {
      timerRef.current = window.setTimeout(tick, INGEST_POLL_INTERVAL_MS);
    }
    return () => {
      cancelledRef.current = true;
      clearTimer();
    };
  }, [clearTimer, enabled, kbId, pageVersion, tick]);

  const resetPolling = useCallback(() => {
    idleRoundsRef.current = 0;
    signatureRef.current = {};
  }, []);

  return { resetPolling };
};

export default useDocumentListPolling;
