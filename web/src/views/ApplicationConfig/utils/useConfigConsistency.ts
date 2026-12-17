import { useCallback, useRef } from 'react';
import { App } from 'antd';
import { useTranslation } from 'react-i18next';

/**
 * Config consistency check hook.
 *
 * When the config page opens, `cacheConfig` stores the `updated_at` returned by
 * the API as the baseline. Before saving or debugging, `checkConsistency`
 * re-fetches the latest config and compares its `updated_at`; if it was modified
 * by another page or user, a warning is shown and `false` is returned (the caller
 * should block the action). After a successful save, `syncCacheAfterSave` re-syncs
 * the local baseline.
 *
 * @param getConfigFn - GET endpoint that returns the latest config, taking the app id
 */
export function useConfigConsistency(getConfigFn: (id: string) => Promise<unknown>) {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const cachedUpdatedAtRef = useRef<number | undefined>(undefined);

  /** Record the initial config's update time as the comparison baseline. */
  const cacheConfig = useCallback((config: { updated_at?: number } | null | undefined) => {
    cachedUpdatedAtRef.current = config?.updated_at;
  }, []);

  /**
   * Re-fetch the latest config and compare it against the local cached baseline.
   * @returns true when consistent; false when modified elsewhere (with a warning shown);
   *          true on API errors (does not block the action).
   */
  const checkConsistency = useCallback((id: string): Promise<boolean> => {
    return getConfigFn(id)
      .then((res) => {
        const latestUpdatedAt = (res as { updated_at?: number } | undefined)?.updated_at;
        const cached = cachedUpdatedAtRef.current;
        if (cached !== undefined && latestUpdatedAt !== undefined && cached !== latestUpdatedAt) {
          message.warning(t('application.configModifiedTip'));
          return false;
        }
        return true;
      })
      .catch(() => true);
  }, [getConfigFn, message, t]);

  /**
   * Re-sync the local baseline after a successful save: prefer the `updated_at`
   * from the save response, falling back to a re-fetch when it is missing.
   */
  const syncCacheAfterSave = useCallback((id: string, res: unknown): void => {
    const updatedAt = (res as { updated_at?: number } | undefined)?.updated_at;
    if (updatedAt !== undefined) {
      cachedUpdatedAtRef.current = updatedAt;
      return;
    }
    getConfigFn(id)
      .then((latest) => {
        cachedUpdatedAtRef.current = (latest as { updated_at?: number } | undefined)?.updated_at;
      })
      .catch(() => undefined);
  }, [getConfigFn]);

  return { cacheConfig, checkConsistency, syncCacheAfterSave };
}
