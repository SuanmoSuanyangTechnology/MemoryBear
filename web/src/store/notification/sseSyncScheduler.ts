export interface SSESyncScheduler {
  schedule: (useCursor: boolean) => void;
  clear: () => void;
}

/**
 * Coalesces bursts of SSE refresh hints into a single /notifications/sync call.
 * If any event in the coalescing window requires a cursorless full sync
 * (`useCursor = false`), the flushed sync runs cursorless.
 */
export const createSSESyncScheduler = (
  windowMs: number,
  onFlush: (useCursor: boolean) => void,
): SSESyncScheduler => {
  let timer: ReturnType<typeof setTimeout> | null = null;
  let pendingUseCursor = true;

  const clear = () => {
    if (timer) clearTimeout(timer);
    timer = null;
    pendingUseCursor = true;
  };

  const schedule = (useCursor: boolean) => {
    if (!useCursor) pendingUseCursor = false;
    if (timer) clearTimeout(timer);

    timer = setTimeout(() => {
      timer = null;
      const shouldUseCursor = pendingUseCursor;
      pendingUseCursor = true;
      onFlush(shouldUseCursor);
    }, windowMs);
  };

  return { schedule, clear };
};
