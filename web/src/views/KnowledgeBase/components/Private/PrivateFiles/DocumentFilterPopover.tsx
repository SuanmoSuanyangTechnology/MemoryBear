import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Button, DatePicker, Flex, Popover } from 'antd';
import { CloseOutlined, FilterOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import {
  EMPTY_DOCUMENT_FILTERS,
  FILE_TYPE_OPTIONS,
  PARSE_STATUS_OPTIONS,
  QUICK_RANGES,
  SOURCE_OPTIONS,
  buildFilterChips,
  cloneDocumentFilters,
  countDocumentFilters,
  fileTypeOptionKey,
  isEmptyDocumentFilters,
  matchQuickRange,
  parseStatusOptionKey,
  quickRangeDates,
  quickRangeKey,
  sourceOptionKey,
  type DocumentFilters,
} from './documentFilters';

interface DocumentFilterPopoverProps {
  /** Currently applied filters. */
  value: DocumentFilters;
  /** Called with the draft filters when the user confirms with "Done". */
  onChange: (filters: DocumentFilters) => void;
}

const PILL_CLASS = 'rb:inline-flex rb:items-center rb:rounded-[6px] rb:border rb:px-2.5! rb:py-[3px]! rb:text-[12px] rb:leading-[18px] rb:cursor-pointer rb:transition-colors';
const PILL_IDLE_CLASS = 'rb:border-[#DFE4ED] rb:bg-white rb:text-[#3F4650] rb:hover:border-primary-600 rb:hover:text-primary-600';
const PILL_ACTIVE_CLASS = 'rb:border-primary-600 rb:bg-primary-600 rb:text-white rb:hover:border-primary-600 rb:hover:bg-primary-600 rb:hover:text-white';

const FilterGroup = ({ title, children }: { title: string; children: ReactNode }) => (
  <div>
    <div className="rb:mb-1.5! rb:text-[12px] rb:font-medium rb:text-gray-600">{title}</div>
    <Flex wrap gap={6}>{children}</Flex>
  </div>
);

const FilterPill = ({ active, label, onClick }: { active: boolean; label: string; onClick: () => void }) => (
  <button
    type="button"
    aria-pressed={active}
    className={clsx(PILL_CLASS, active ? PILL_ACTIVE_CLASS : PILL_IDLE_CLASS)}
    onClick={onClick}
  >
    {label}
  </button>
);

/** Filter popover for the document list: file types, parsing status, source, and upload time. */
const DocumentFilterPopover = ({ value, onChange }: DocumentFilterPopoverProps) => {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState<DocumentFilters>(() => cloneDocumentFilters(value));
  const wasOpenRef = useRef(false);
  const activeCount = countDocumentFilters(value);

  useEffect(() => {
    // Sync the draft only when the popover opens, so parent re-renders while editing do not overwrite it.
    if (open && !wasOpenRef.current) setDraft(cloneDocumentFilters(value));
    wasOpenRef.current = open;
  }, [open, value]);

  const toggle = <K extends 'fileTypes' | 'parseStatuses' | 'sources'>(
    key: K,
    item: DocumentFilters[K][number],
  ) => {
    setDraft((previous) => {
      const next = cloneDocumentFilters(previous);
      const list = next[key] as Array<DocumentFilters[K][number]>;
      const index = list.indexOf(item);
      if (index >= 0) list.splice(index, 1);
      else list.push(item);
      return next;
    });
  };

  const applyQuickRange = (range: (typeof QUICK_RANGES)[number]) => {
    setDraft((previous) => ({ ...previous, dateRange: quickRangeDates(range) }));
  };

  const content = (
    <Flex vertical className="rb:w-85 rb:gap-3.5!">
      <FilterGroup title={t('knowledgeBase.filters.fileType')}>
        {FILE_TYPE_OPTIONS.map((option) => (
          <FilterPill
            key={option}
            active={draft.fileTypes.includes(option)}
            label={t(fileTypeOptionKey(option))}
            onClick={() => toggle('fileTypes', option)}
          />
        ))}
      </FilterGroup>
      <FilterGroup title={t('knowledgeBase.filters.parseStatus')}>
        {PARSE_STATUS_OPTIONS.map((option) => (
          <FilterPill
            key={option}
            active={draft.parseStatuses.includes(option)}
            label={t(parseStatusOptionKey(option))}
            onClick={() => toggle('parseStatuses', option)}
          />
        ))}
      </FilterGroup>
      <FilterGroup title={t('knowledgeBase.filters.source')}>
        {SOURCE_OPTIONS.map((option) => (
          <FilterPill
            key={option}
            active={draft.sources.includes(option)}
            label={t(sourceOptionKey(option))}
            onClick={() => toggle('sources', option)}
          />
        ))}
      </FilterGroup>
      <div>
        <div className="rb:mb-1.5! rb:text-[12px] rb:font-medium rb:text-gray-600">
          {t('knowledgeBase.filters.filterUploadTime')}
        </div>
        <Flex wrap gap={6} className="rb:mb-1.5!">
          {QUICK_RANGES.map((range) => (
            <FilterPill
              key={range}
              active={matchQuickRange(draft.dateRange) === range}
              label={t(quickRangeKey(range))}
              onClick={() => applyQuickRange(range)}
            />
          ))}
        </Flex>
        <DatePicker.RangePicker
          size="small"
          className="rb:w-full!"
          value={draft.dateRange}
          placeholder={[t('knowledgeBase.filters.startDate'), t('knowledgeBase.filters.endDate')]}
          onChange={(dates) => setDraft((previous) => ({
            ...previous,
            dateRange: dates ? [dates[0], dates[1]] : null,
          }))}
        />
      </div>
      <Flex align="center" justify="space-between" className="rb:border-t rb:border-t-[#F0F2F5] rb:pt-2.5!">
        <Button
          type="link"
          size="small"
          className="rb:px-0!"
          disabled={isEmptyDocumentFilters(draft)}
          onClick={() => setDraft(cloneDocumentFilters(EMPTY_DOCUMENT_FILTERS))}
        >
          {t('knowledgeBase.filters.clearAll')}
        </Button>
        <Button
          type="primary"
          size="small"
          onClick={() => {
            onChange(draft);
            setOpen(false);
          }}
        >
          {t('knowledgeBase.filters.done')}
        </Button>
      </Flex>
    </Flex>
  );

  return (
    <Popover
      open={open}
      onOpenChange={setOpen}
      content={content}
      trigger="click"
      placement="bottomLeft"
      classNames={{ body: 'rb:p-3!' }}
    >
      <Button icon={<FilterOutlined />}>
        {t('knowledgeBase.filters.button')}
        {activeCount > 0 && (
          <span className="rb:ml-1 rb:inline-flex rb:min-w-4.5 rb:h-4.5 rb:items-center rb:justify-center rb:rounded-full rb:bg-primary-600 rb:px-1.25 rb:text-[11px] rb:leading-4.5 rb:font-medium rb:text-white">
            {activeCount}
          </span>
        )}
      </Button>
    </Popover>
  );
};

interface ActiveFilterBarProps {
  value: DocumentFilters;
  onChange: (filters: DocumentFilters) => void;
}

/** Chips of the applied filters, each removable, plus a clear-all action. */
export const ActiveFilterBar = ({ value, onChange }: ActiveFilterBarProps) => {
  const { t } = useTranslation();
  const chips = buildFilterChips(value, t);
  if (chips.length === 0) return null;
  return (
    <Flex wrap align="center" gap={6} className="rb:shrink-0! rb:border-b rb:border-b-[#F0F2F5] rb:bg-[#FAFBFD] rb:px-4! rb:py-2! rb:text-[12px]">
      <span className="rb:text-[#8C939D]">{t('knowledgeBase.filters.activeLabel')}</span>
      {chips.map((chip) => (
        <span
          key={chip.key}
          className="rb:inline-flex rb:items-center rb:gap-1 rb:rounded-md rb:border rb:border-gray-400 rb:bg-white rb:px-2! rb:py-0.5! rb:leading-4.5 rb:text-gray-800"
        >
          {chip.label}
          <button
            type="button"
            aria-label={t('knowledgeBase.filters.removeFilter', { label: chip.label })}
            className="rb:inline-flex rb:items-center rb:border-0 rb:bg-transparent rb:p-0! rb:text-[10px] rb:text-[#8C939D] rb:cursor-pointer rb:hover:text-primary-600"
            onClick={() => onChange(chip.remove(value))}
          >
            <CloseOutlined />
          </button>
        </span>
      ))}
      <Button
        type="link"
        size="small"
        className="rb:h-auto! rb:px-1! rb:text-[12px]!"
        onClick={() => onChange(cloneDocumentFilters(EMPTY_DOCUMENT_FILTERS))}
      >
        {t('knowledgeBase.filters.clearAll')}
      </Button>
    </Flex>
  );
};

export default DocumentFilterPopover;
