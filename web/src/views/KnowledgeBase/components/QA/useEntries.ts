import { useCallback, useEffect, useMemo, useState } from 'react';
import { getQaEntries, getQaEntry } from '@/api/qaEntries';
import type { QaEntry, QaList } from '../../qaTypes';

export type Filter = 'all' | 'enabled' | 'disabled';
const needsIndex = ({ indexing }: QaEntry) => indexing.status === 'pending' || indexing.status === 'indexing';

export function useEntries(kb: string) {
  const [keyword, setKeyword] = useState('');
  const [filter, setFilter] = useState<Filter>('all');
  const [page, setPage] = useState(1);
  const [revision, setRevision] = useState(0);
  const [data, setData] = useState<QaList>();
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState(false);
  const [paused, setPaused] = useState(false);
  const [input, setInput] = useState('');
  const criteria = useMemo(() => ({
    keyword: keyword || undefined,
    is_enabled: filter === 'all' ? undefined : filter === 'enabled',
  }), [keyword, filter]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      if (keyword === input.trim()) return;
      setKeyword(input.trim());
      setPage(1);
    }, 300);
    return () => clearTimeout(timer);
  }, [keyword, input]);

  const refresh = useCallback((reset = false) => {
    if (reset) {
      setFilter('all');
      setKeyword('');
      setInput('');
      setPage(1);
    }
    setRevision(value => value + 1);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    setLoading(true);
    setFailed(false);
    setPaused(false);
    let timer: number;
    // 只轮询正在索引的条目。大量条目同时索引时合并为一次列表请求。
    const watch = (result: QaList) => {
      const pending = result.items.filter(needsIndex);
      if (!pending.length || signal.aborted) return;
      timer = window.setTimeout(async () => {
        if (document.hidden) return watch(result);
        try {
          if (pending.length > 3) {
            await load(true);
            return;
          }
          const updates = await Promise.all(pending.map(row => getQaEntry(kb, row.id, signal)));
          if (signal.aborted) return;
          const changed = updates.some((row, i) => row.row_version !== pending[i].row_version);
          if (changed) return void load(true);
          const latest = { ...result, items: result.items.map(row => updates.find(item => item.id === row.id) ?? row) };
          setData(latest);
          watch(latest);
        } catch {
          if (!signal.aborted) setPaused(true);
        }
      }, 2000);
    };
    const load = async (silent: boolean) => {
      try {
        const result = await getQaEntries(kb, { ...criteria, page, pagesize: 20 }, signal);
        if (signal.aborted) return;
        if (page > 1 && !result.items.length) {
          setPage(Math.max(1, Math.ceil(result.page.total / result.page.pagesize)));
          return;
        }
        setData(result);
        watch(result);
      } catch {
        if (!signal.aborted) {
          if (silent) setPaused(true);
          else setFailed(true);
        }
      } finally {
        if (!signal.aborted && !silent) setLoading(false);
      }
    };
    void load(false);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [kb, criteria, page, revision]);

  return {
    input, setInput, criteria, filter, page, setPage, data, loading, failed, paused, refresh,
    changeFilter: (value: Filter) => { setFilter(value); setPage(1); },
  };
}
