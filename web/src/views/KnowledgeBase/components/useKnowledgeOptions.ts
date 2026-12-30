import { useEffect, useRef, useState } from 'react';
import { getKnowledgeModelOptions } from '@/api/knowledgeBaseV1';
import { modelGroups, type KnowledgeModelOptions } from '../modelOptions';

/** Only the latest open or retry may initialize the form. Never reuse options across workspaces. */
export function useKnowledgeOptions() {
  const [models, setModels] = useState<KnowledgeModelOptions | null>(null);
  const [failed, setFailed] = useState(false);
  const version = useRef(0);
  const retryRef = useRef<() => void>(() => {});

  const reset = () => {
    version.current++;
    retryRef.current = () => {};
    setModels(null);
    setFailed(false);
  };

  useEffect(() => () => { version.current++; }, []);

  function load<T>(fetchConfig: () => Promise<T>, initialize: (data: T, models: KnowledgeModelOptions) => void) {
    reset();
    const current = version.current;
    retryRef.current = () => load(fetchConfig, initialize);
    void Promise.all([fetchConfig(), getKnowledgeModelOptions()])
      .then(([data, options]) => {
        if (current !== version.current) return;
        if (!modelGroups.every(group => Array.isArray(options?.[group]))) {
          setFailed(true);
          return;
        }
        initialize(data, options);
        setModels(options);
      })
      .catch(() => {
        if (current === version.current) setFailed(true);
      });
  }

  return { models, failed, load, reset, retry: () => retryRef.current() };
}
