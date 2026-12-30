import { LoadingOutlined } from '@ant-design/icons';
import type { TFunction } from 'i18next';

import StatusTag, { type StatusTagProps } from '@/components/StatusTag';
import type { V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';
import { getDocumentStatusDisplay, type DisplayTone } from './documentStatus';

const TONE_TO_STATUS: Record<DisplayTone, StatusTagProps['status']> = {
  success: 'success',
  error: 'error',
  warning: 'warning',
  info: 'default',
  muted: 'default',
};

/** Gray dot for waiting/cancelled statuses, matching the non-terminal tone. */
const MUTED_DOT_CLASS = 'rb:bg-[#A8A9AA]';

interface DocumentStatusCellProps {
  record: V1DocumentsItem;
  t: TFunction;
  onOpenTrace: (record: V1DocumentsItem) => void;
}

/** List status column: every status renders through StatusTag; clickable states open the Trace drawer. */
const DocumentStatusCell = ({ record, t, onOpenTrace }: DocumentStatusCellProps) => {
  const display = getDocumentStatusDisplay(record, t);
  const tone = display.tone ?? 'muted';
  const tag = (
    <StatusTag
      status={display.status ?? TONE_TO_STATUS[tone]}
      strokeColor={!display.status && tone === 'muted' ? MUTED_DOT_CLASS : undefined}
      text={(
        <span className="rb:inline-flex rb:min-w-0 rb:items-center rb:gap-1 rb:whitespace-nowrap">
          {display.loading && <LoadingOutlined className="rb:text-primary-600!" />}
          {display.text}
        </span>
      )}
    />
  );
  if (!display.openTrace) return tag;
  return (
    <button
      type="button"
      onClick={() => onOpenTrace(record)}
      className="rb:inline-flex rb:max-w-full rb:min-w-0 rb:border-0 rb:bg-transparent rb:p-0! rb:text-left rb:cursor-pointer rb:hover:underline"
    >
      {tag}
    </button>
  );
};

export default DocumentStatusCell;
