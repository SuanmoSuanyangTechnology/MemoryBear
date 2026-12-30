import axios from 'axios';

import type { TraceOverallStatus } from './utils';

export const POLL_INTERVAL_MS = 3000;
export const SYNC_FOLLOWUP_FIRST_MS = 3000;
export const SYNC_FOLLOWUP_SECOND_MS = 60000;
export const MAX_SYNC_FOLLOWUPS = 2;

export const STATUS_KEYS: Record<TraceOverallStatus, string> = {
  completed: 'completed',
  running: 'running',
  pending: 'pending',
  waiting_dispatch: 'waiting_dispatch',
  dispatch_unknown: 'dispatch_unknown',
  finalizing: 'finalizing',
  failed: 'failed',
  partial_failed: 'partial_failed',
  retry_wait: 'retry_wait',
  cancelled: 'cancelled',
  unrecorded: 'unrecorded',
  skipped: 'skipped',
  disabled: 'disabled',
  not_run: 'not_run',
};

const FOCUS_RING_CLASS =
  'rb:[&_button:focus-visible]:outline-2! rb:[&_button:focus-visible]:outline-gray-900! rb:[&_button:focus-visible]:outline-offset-2!';

export const getDrawerClassNames = (isSmallScreen: boolean) => ({
  header: `${isSmallScreen ? 'rb:p-4!' : 'rb:px-6! rb:py-[18px]!'} ${FOCUS_RING_CLASS}`,
  body: `${isSmallScreen ? 'rb:p-4!' : 'rb:px-6! rb:pt-5! rb:pb-6!'} rb:overflow-x-hidden! rb:overflow-y-auto! ${FOCUS_RING_CLASS}`,
});

export const BADGE_CLASS =
  'rb:shrink-0 rb:rounded-[4px] rb:px-[7px] rb:py-px rb:text-[12px] rb:leading-5';

export const BADGE_STATUS_CLASS: Partial<Record<TraceOverallStatus, string>> = {
  completed: 'rb:bg-[#EFF9F2] rb:text-[#25803D]',
  failed: 'rb:bg-[#FFF3EF] rb:text-[#C23C2C]',
  partial_failed: 'rb:bg-[#FFF7E8] rb:text-[#935310]',
  running: 'rb:bg-primary-50 rb:text-primary-600',
  finalizing: 'rb:bg-primary-50 rb:text-primary-600',
  retry_wait: 'rb:bg-[#FFF7E8] rb:text-[#935310]',
  waiting_dispatch: 'rb:bg-[#F1F2F4] rb:text-gray-600',
  dispatch_unknown: 'rb:bg-[#FFF7E8] rb:text-[#935310]',
};

export const NOTICE_CLASS = 'rb:my-4! rb:rounded-lg rb:px-4! rb:py-3! rb:text-[13px] rb:leading-5';

export const SUMMARY_STRONG_CLASS = 'rb:ml-[5px] rb:font-medium rb:text-gray-800';

export const ERROR_STATE_CLASS = 'rb:py-10! rb:text-center rb:text-[13px] rb:text-gray-600';

export const getErrorInfo = (error: unknown): { status?: number; code?: number } => {
  if (axios.isAxiosError(error)) {
    const data = error.response?.data as { code?: number } | undefined;
    return { status: error.response?.status, code: data?.code };
  }
  if (error && typeof error === 'object') {
    const data = error as { code?: number; status?: number };
    return { status: data.status, code: data.code };
  }
  return {};
};
