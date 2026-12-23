import { useCallback, useEffect, useMemo, useState } from 'react';
import { getQaEntries } from '@/api/qaEntries';
import type { QaList } from '../../qaTypes';

export type Filter = 'all' | 'enabled' | 'disabled';
export function useEntries(kb: string) {
  const [keyword, setKeyword] = useState('');
  const [filter, setFilter] = useState<Filter>('all');
  const [page, setPage] = useState(1);
  const [revision, setRevision] = useState(0);
  const [data, setData] = useState<QaList>();
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState(false);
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
    const load = async () => {
      try {
        const result = await getQaEntries(kb, { ...criteria, page, pagesize: 20 }, signal);
        if (signal.aborted) return;
        if (page > 1 && !result.items.length) {
          setPage(Math.max(1, Math.ceil(result.page.total / result.page.pagesize)));
          return;
        }
        setData(result);
      } catch {
        if (!signal.aborted) setFailed(true);
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    };
    void load();
    return () => controller.abort();
  }, [kb, criteria, page, revision]);

  return {
    input, setInput, criteria, filter, page, setPage, data, loading, failed, refresh,
    changeFilter: (value: Filter) => { setFilter(value); setPage(1); },
  };
}
