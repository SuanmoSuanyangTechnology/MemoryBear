import { useState } from 'react';
import { Button, Flex, Tooltip } from 'antd';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { formatDateTime } from '@/utils/format';
import type { QaEntry } from '../../qaTypes';

export type EntryAction = 'edit' | 'toggle' | 'delete';

interface EntryCardProps {
  entry: QaEntry;
  busy: boolean;
  pendingAction?: EntryAction;
  canEdit: boolean;
  canToggle: boolean;
  canDelete: boolean;
  act: (entry: QaEntry, action: EntryAction) => void;
}

interface PhrasesProps {
  values: string[];
  negative?: boolean;
}

const cardClass = 'rb:min-w-0 rb:px-[18px]! rb:pt-[17px]! rb:pb-2.5! rb:bg-white rb:rounded-lg rb:text-[13px] rb:leading-[1.6] rb:transition-shadow rb:duration-150 rb:hover:shadow-[0px_2px_8px_0px_rgba(23,23,25,0.16)] rb:@max-[600px]:px-3!';
const badgeClass = 'rb:shrink-0 rb:h-[22px] rb:px-2! rb:rounded-md rb:text-xs rb:bg-gray-100 rb:text-gray-600';
const statusDotClass = "rb:before:content-[''] rb:before:w-1.5 rb:before:h-1.5 rb:before:rounded-full rb:before:bg-current";
const markerClass = 'rb:inline-grid rb:place-items-center rb:w-[22px] rb:h-[22px] rb:flex-none rb:rounded-md rb:text-[13px] rb:font-semibold';
const answerTextClass = 'rb:flex-1 rb:min-w-0 rb:whitespace-pre-wrap rb:break-words rb:[overflow-wrap:anywhere] rb:text-slate-300 rb:text-sm rb:leading-[22px] rb:m-0';
const chipClass = 'rb:px-2 rb:py-0.5 rb:rounded-[5px] rb:[overflow-wrap:anywhere]';

/** Similar / negative phrases chips with a show-all toggle for long lists. */
function Phrases({ values, negative = false }: PhrasesProps) {
  const { t } = useTranslation();
  const [showAll, setShowAll] = useState(false);
  const title = t(
    negative
      ? 'knowledgeBase.qaLibrary.negative_questions'
      : 'knowledgeBase.qaLibrary.similar_questions',
  );
  if (!values.length) {
    return (
      <Flex align="start" gap={8} className="rb:text-gray-600 rb:text-xs">
        <span className="rb:flex-[0_0_70px] rb:leading-5.75">{title}</span>
        <span className="rb:text-gray-600 rb:text-xs">
          {t('knowledgeBase.qaLibrary.none', { title })}
        </span>
      </Flex>
    );
  }
  return (
    <Flex align="start" gap={8} className="rb:text-gray-600 rb:text-xs">
      <span className="rb:flex-[0_0_70px] rb:leading-5.75">
        {title} ({values.length})
      </span>
      <Flex align="center" wrap gap={5} className="rb:min-w-0">
        {(showAll ? values : values.slice(0, 3)).map(text => (
          <span
            key={text}
            className={clsx(
              chipClass,
              negative ? 'rb:bg-red-50 rb:text-red-400' : 'rb:bg-blue-50 rb:text-blue-500',
            )}
          >
            {text}
          </span>
        ))}
        {values.length > 3 && (
          <button
            type="button"
            aria-expanded={showAll}
            onClick={() => setShowAll(!showAll)}
            className="rb:text-primary-600 rb:border-0 rb:bg-transparent rb:cursor-pointer rb:px-2 rb:py-0.5 rb:rounded-[5px] rb:wrap-anywhere rb:hover:bg-blue-50"
          >
            {showAll ? t('knowledgeBase.qaLibrary.collapse') : `+${values.length - 3}`}
          </button>
        )}
      </Flex>
    </Flex>
  );
}

/** Single Q&A entry card: question, collapsible answer, phrase chips and row actions. */
export default function EntryCard({
  entry,
  busy,
  pendingAction,
  canEdit,
  canToggle,
  canDelete,
  act,
}: EntryCardProps) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const canExpand = entry.standard_answer.length > 96 || /[\r\n]/.test(entry.standard_answer);
  const source = entry.source === '手动创建' ? t('knowledgeBase.qaLibrary.manual') : entry.source;

  return (
    <Flex
      component="article"
      vertical
      gap={12}
      className={cardClass}
      aria-busy={!!pendingAction}
    >
      <Flex align="start" gap={10}>
        <span className={clsx(markerClass, 'rb:bg-blue-50 rb:text-blue-500')}>Q</span>
        <h3 className="rb:m-0 rb:text-gray-900 rb:font-semibold rb:leading-[1.55] rb:[overflow-wrap:anywhere] rb:flex-1 rb:text-sm">
          {entry.standard_question}
        </h3>
        <Flex
          align="center"
          gap={5}
          className={clsx(
            badgeClass,
            statusDotClass,
            entry.is_enabled && 'rb:bg-green-50 rb:text-green-600',
          )}
        >
          {t(entry.is_enabled ? 'knowledgeBase.qaLibrary.enabled' : 'knowledgeBase.qaLibrary.disabled')}
        </Flex>
      </Flex>
      <Flex align="start" gap={10} className="rb:p-3! rb:bg-gray-50 rb:rounded-lg">
        <span className={clsx(markerClass, 'rb:bg-green-100 rb:text-green-900')}>A</span>
        <div className={answerTextClass}>
          <div className={clsx(canExpand && !expanded && 'rb:line-clamp-3')}>
            {entry.standard_answer}
          </div>
          {canExpand && (
            <button
              type="button"
              aria-expanded={expanded}
              onClick={() => setExpanded(open => !open)}
              className="rb:block rb:p-0 rb:border-0 rb:bg-transparent rb:text-primary-600 rb:text-[13px] rb:cursor-pointer rb:mt-1 rb:hover:underline"
            >
              {t(expanded ? 'knowledgeBase.qaLibrary.collapse' : 'knowledgeBase.qaLibrary.expand')}
            </button>
          )}
        </div>
      </Flex>
      <Flex vertical gap={8}>
        <Phrases values={entry.similar_questions} />
        <Phrases values={entry.negative_questions} negative />
      </Flex>
      <Flex
        align="center"
        wrap
        gap={8}
        className="rb:mt-auto! rb:pt-2.5! rb:text-gray-600 rb:border-t rb:border-gray-200 rb:text-xs rb:@max-[1040px]:gap-[5px]!"
      >
        <Tooltip title={source}>
          <span className="rb:overflow-hidden rb:text-ellipsis rb:whitespace-nowrap rb:min-w-[68px] rb:max-w-[45%] rb:flex-[0_1_auto]">
            {t('knowledgeBase.qaLibrary.source', { source })}
          </span>
        </Tooltip>
        <time className="rb:whitespace-nowrap rb:before:content-['·'] rb:before:mr-[7px]">
          {formatDateTime(entry.updated_at, 'YYYY-MM-DD HH:mm')}
        </time>
        {(canEdit || canToggle || canDelete) && (
          <Flex
            align="center"
            className="rb:ml-auto! rb:[&_.ant-btn]:px-1.5 rb:[&_.ant-btn]:text-[13px] rb:@max-[600px]:w-full! rb:@max-[600px]:justify-end!"
          >
            {canEdit && (
              <Button
                type="link"
                size="small"
                loading={pendingAction === 'edit'}
                disabled={busy}
                onClick={() => act(entry, 'edit')}
              >
                {t('common.edit')}
              </Button>
            )}
            {canToggle && (
              <Button
                type="link"
                size="small"
                loading={pendingAction === 'toggle'}
                disabled={busy}
                onClick={() => act(entry, 'toggle')}
              >
                {t(entry.is_enabled ? 'knowledgeBase.qaLibrary.disable' : 'common.enable')}
              </Button>
            )}
            {canDelete && (
              <Button
                type="link"
                size="small"
                danger
                loading={pendingAction === 'delete'}
                disabled={busy}
                onClick={() => act(entry, 'delete')}
              >
                {t('common.delete')}
              </Button>
            )}
          </Flex>
        )}
      </Flex>
    </Flex>
  );
}
