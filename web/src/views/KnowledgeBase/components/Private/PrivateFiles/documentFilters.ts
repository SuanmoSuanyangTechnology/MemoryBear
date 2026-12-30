import dayjs, { type Dayjs } from 'dayjs';
import type { TFunction } from 'i18next';

export const FILE_TYPE_OPTIONS = ['pdf', 'word', 'markdown', 'excel', 'ppt', 'text', 'image', 'other'] as const;
export const PARSE_STATUS_OPTIONS = ['ready', 'processing', 'waiting', 'failed', 'cancelled'] as const;
export const SOURCE_OPTIONS = ['space', 'website', 'third_party'] as const;
export const QUICK_RANGES = ['d7', 'd30', 'd90'] as const;

export type DocumentFileType = (typeof FILE_TYPE_OPTIONS)[number];
export type DocumentParseStatus = (typeof PARSE_STATUS_OPTIONS)[number];
export type DocumentSource = (typeof SOURCE_OPTIONS)[number];
export type QuickRange = (typeof QUICK_RANGES)[number];

/** Typed i18n keys for filter option labels, centralised to avoid stringly-typed template lookups. */
export type FileTypeOptionKey = `knowledgeBase.filters.fileTypeOptions.${DocumentFileType}`;
export type ParseStatusOptionKey = `knowledgeBase.filters.parseStatusOptions.${DocumentParseStatus}`;
export type SourceOptionKey = `knowledgeBase.filters.sourceOptions.${DocumentSource}`;
export type QuickRangeKey = `knowledgeBase.filters.quickRange.${QuickRange}`;

export const fileTypeOptionKey = (option: DocumentFileType): FileTypeOptionKey =>
  `knowledgeBase.filters.fileTypeOptions.${option}`;
export const parseStatusOptionKey = (option: DocumentParseStatus): ParseStatusOptionKey =>
  `knowledgeBase.filters.parseStatusOptions.${option}`;
export const sourceOptionKey = (option: DocumentSource): SourceOptionKey =>
  `knowledgeBase.filters.sourceOptions.${option}`;
export const quickRangeKey = (range: QuickRange): QuickRangeKey =>
  `knowledgeBase.filters.quickRange.${range}`;

const QUICK_RANGE_DAYS: Record<QuickRange, number> = { d7: 7, d30: 30, d90: 90 };

export interface DocumentFilters {
  fileTypes: DocumentFileType[];
  parseStatuses: DocumentParseStatus[];
  sources: DocumentSource[];
  dateRange: [Dayjs | null, Dayjs | null] | null;
}

export const EMPTY_DOCUMENT_FILTERS: DocumentFilters = {
  fileTypes: [],
  parseStatuses: [],
  sources: [],
  dateRange: null,
};

const toList = <T extends string>(value: unknown, options: readonly T[]): T[] => {
  if (typeof value !== 'string' || !value.trim()) return [];
  const allowed = new Set<string>(options);
  return Array.from(new Set(value.split(',').map((item) => item.trim()).filter((item) => allowed.has(item)))) as T[];
};

/** Parse a query timestamp that may arrive as a number or a numeric string. */
const toTimestamp = (value: unknown): number | undefined => {
  if (typeof value === 'number') return Number.isFinite(value) ? value : undefined;
  if (typeof value === 'string' && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : undefined;
  }
  return undefined;
};

/** Rebuild the filter UI state from the applied document list query. */
export const filtersFromQuery = (query: Record<string, unknown>): DocumentFilters => {
  const startMs = toTimestamp(query.created_at_start);
  const endMs = toTimestamp(query.created_at_end);
  const start = startMs !== undefined ? dayjs(startMs) : null;
  const endExclusive = endMs !== undefined ? dayjs(endMs).subtract(1, 'millisecond') : null;
  return {
    fileTypes: toList(query.file_types, FILE_TYPE_OPTIONS),
    parseStatuses: toList(query.parse_statuses, PARSE_STATUS_OPTIONS),
    sources: toList(query.sources, SOURCE_OPTIONS),
    dateRange: start || endExclusive ? [start, endExclusive] : null,
  };
};

/** Merge filter state into the document list query; undefined clears a filter. */
export const filtersToQueryPatch = (filters: DocumentFilters): Record<string, unknown> => {
  const [start, end] = filters.dateRange ?? [null, null];
  return {
    file_types: filters.fileTypes.length ? filters.fileTypes.join(',') : undefined,
    parse_statuses: filters.parseStatuses.length ? filters.parseStatuses.join(',') : undefined,
    sources: filters.sources.length ? filters.sources.join(',') : undefined,
    created_at_start: start ? start.startOf('day').valueOf() : undefined,
    created_at_end: end ? end.endOf('day').add(1, 'millisecond').valueOf() : undefined,
  };
};

export const cloneDocumentFilters = (filters: DocumentFilters): DocumentFilters => ({
  fileTypes: [...filters.fileTypes],
  parseStatuses: [...filters.parseStatuses],
  sources: [...filters.sources],
  dateRange: filters.dateRange ? [filters.dateRange[0], filters.dateRange[1]] : null,
});

export const isEmptyDocumentFilters = (filters: DocumentFilters): boolean => (
  filters.fileTypes.length === 0
  && filters.parseStatuses.length === 0
  && filters.sources.length === 0
  && !filters.dateRange?.[0]
  && !filters.dateRange?.[1]
);

export const countDocumentFilters = (filters: DocumentFilters): number => (
  filters.fileTypes.length
  + filters.parseStatuses.length
  + filters.sources.length
  + (filters.dateRange?.[0] || filters.dateRange?.[1] ? 1 : 0)
);

/** Resolve the inclusive date range for a quick range preset. */
export const quickRangeDates = (range: QuickRange, base: Dayjs = dayjs()): [Dayjs, Dayjs] => {
  const end = base.endOf('day');
  const start = base.subtract(QUICK_RANGE_DAYS[range], 'day').startOf('day');
  return [start, end];
};

export const matchQuickRange = (
  dateRange: [Dayjs | null, Dayjs | null] | null,
  base: Dayjs = dayjs(),
): QuickRange | null => {
  const [start, end] = dateRange ?? [null, null];
  if (!start || !end) return null;
  return QUICK_RANGES.find((range) => {
    const [presetStart, presetEnd] = quickRangeDates(range, base);
    return presetStart.isSame(start, 'day') && presetEnd.isSame(end, 'day');
  }) ?? null;
};

export interface DocumentFilterChip {
  key: string;
  label: string;
  /** Return a copy of the filters with this condition removed. */
  remove: (filters: DocumentFilters) => DocumentFilters;
}

/** Build the active filter chips shown under the toolbar. */
export const buildFilterChips = (filters: DocumentFilters, t: TFunction): DocumentFilterChip[] => {
  const chips: DocumentFilterChip[] = [];
  filters.fileTypes.forEach((value) => {
    const label = t('knowledgeBase.filters.chip.fileType', {
      value: t(fileTypeOptionKey(value)),
    });
    chips.push({
      key: `file_type:${value}`,
      label,
      remove: (current) => ({ ...current, fileTypes: current.fileTypes.filter((item) => item !== value) }),
    });
  });
  filters.parseStatuses.forEach((value) => {
    const label = t('knowledgeBase.filters.chip.parseStatus', {
      value: t(parseStatusOptionKey(value)),
    });
    chips.push({
      key: `parse_status:${value}`,
      label,
      remove: (current) => ({ ...current, parseStatuses: current.parseStatuses.filter((item) => item !== value) }),
    });
  });
  filters.sources.forEach((value) => {
    const label = t('knowledgeBase.filters.chip.source', {
      value: t(sourceOptionKey(value)),
    });
    chips.push({
      key: `source:${value}`,
      label,
      remove: (current) => ({ ...current, sources: current.sources.filter((item) => item !== value) }),
    });
  });
  const [start, end] = filters.dateRange ?? [null, null];
  if (start || end) {
    const rangeText = [start, end].map((date) => (date ? date.format('YYYY-MM-DD') : '')).filter(Boolean).join(' ~ ');
    chips.push({
      key: 'created_at',
      label: t('knowledgeBase.filters.chip.uploadTime', { value: rangeText }),
      remove: (current) => ({ ...current, dateRange: null }),
    });
  }
  return chips;
};
