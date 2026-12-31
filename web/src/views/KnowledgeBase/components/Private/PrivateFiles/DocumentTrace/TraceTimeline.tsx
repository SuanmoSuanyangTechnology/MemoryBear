import { Button, Flex, Tooltip } from 'antd';
import { CaretDownOutlined, CaretRightOutlined } from '@ant-design/icons';
import type { TFunction } from 'i18next';
import clsx from 'clsx';

import { formatTraceAxisDuration, formatTraceDuration, type DocumentTrace, type TraceOutputGroup, type TraceOutputItem, type TraceRowStatus, type TraceStage } from './utils';

const GRID_POSITIONS = [0, 1, 2, 3, 4];

const STATUS_KEYS: Record<TraceRowStatus, string> = {
  completed: 'completed',
  partial_failed: 'partial_failed',
  failed: 'failed',
  running: 'running',
  retry_wait: 'retry_wait',
  pending: 'pending',
  cancelled: 'cancelled',
  skipped: 'skipped',
  disabled: 'disabled',
  not_run: 'not_run',
  unrecorded: 'unrecorded',
};

const ROW_CLASS =
  'rb:grid rb:grid-cols-[var(--label-width)_minmax(0,1fr)] rb:pr-4 rb:max-sm:pr-2';

const STAGE_COMMON_CLASS =
  'rb:min-w-0 rb:gap-[9px]! rb:pr-[18px]! rb:max-sm:gap-1.5! rb:max-sm:pr-2!';

const STAGE_CLASS = clsx(STAGE_COMMON_CLASS, 'rb:py-0! rb:pl-3! rb:max-sm:pl-3.5!');

const SUBROW_STAGE_CLASS = clsx(
  STAGE_COMMON_CLASS,
  'rb:py-1.5! rb:pl-[55px]! rb:max-sm:pl-[34px]!',
);

const DOT_CLASS =
  'rb:size-[7px] rb:shrink-0 rb:rounded-full rb:bg-[#A8A9AA] rb:data-[status=completed]:bg-[#25803D] rb:data-[status=failed]:bg-[#C23C2C] rb:data-[status=partial_failed]:bg-[#C23C2C] rb:data-[status=running]:bg-primary-600 rb:data-[status=retry_wait]:bg-[#DF871F] rb:data-[status=disabled]:bg-[#D4D6D9]';

const SUB_DOT_CLASS =
  'rb:size-1.5 rb:shrink-0 rb:rounded-full rb:bg-[#A8A9AA] rb:data-[status=completed]:bg-[#25803D] rb:data-[status=failed]:bg-[#C23C2C] rb:data-[status=partial_failed]:bg-[#C23C2C] rb:data-[status=running]:bg-primary-600 rb:data-[status=retry_wait]:bg-[#DF871F]';

const DURATION_CLASS =
  'rb:ml-auto! rb:shrink-0 rb:text-[12px] rb:text-gray-600 rb:tabular-nums';

const TRACK_CLASS = 'rb:relative rb:min-w-0 rb:ml-3! rb:max-sm:ml-1!';

const GRIDLINE_CLASS = 'rb:absolute rb:top-0 rb:bottom-0 rb:border-l rb:border-[#E8EBEF]';

const BAR_CLASS =
  'rb:absolute rb:top-[18px] rb:min-w-[2px] rb:h-3 rb:rounded-[2px] rb:bg-[#7BC69A] rb:data-[status=failed]:bg-[#ED9B8E] rb:data-[status=partial_failed]:bg-[#ED9B8E] rb:data-[status=running]:bg-[#8BB4FF] rb:data-[status=retry_wait]:bg-[#EDCB8E]';

const SUB_BAR_CLASS =
  'rb:absolute rb:top-1/2 rb:-translate-y-1/2 rb:min-w-[2px] rb:h-3 rb:rounded-[2px] rb:bg-[#7BC69A] rb:data-[status=failed]:bg-[#ED9B8E] rb:data-[status=partial_failed]:bg-[#ED9B8E] rb:data-[status=running]:bg-[#8BB4FF] rb:data-[status=retry_wait]:bg-[#EDCB8E]';

const TOTAL_BAR_CLASS =
  'rb:absolute rb:top-[17px] rb:min-w-[2px] rb:h-3.5 rb:rounded-[2px] rb:border rb:border-dashed rb:border-[#7BC69A] rb:bg-transparent rb:data-[status=failed]:border-[#ED9B8E] rb:data-[status=partial_failed]:border-[#ED9B8E] rb:data-[status=running]:border-[#8BB4FF] rb:data-[status=retry_wait]:border-[#EDCB8E]';

const EMPTY_STAGE_BASE_CLASS =
  'rb:z-[1] rb:px-[7px] rb:py-0.5 rb:text-[12px] rb:text-gray-600 rb:max-sm:px-1! rb:max-sm:[overflow-wrap:anywhere]!';

const SUBROW_CLASS = clsx(
  ROW_CLASS,
  'rb:relative rb:min-h-9',
  "rb:before:absolute rb:before:top-0 rb:before:bottom-0 rb:before:left-[34px] rb:before:border-l rb:before:border-[#E8EBEF] rb:before:content-['']",
  "rb:after:absolute rb:after:top-1/2 rb:after:left-[34px] rb:after:w-3.5 rb:after:border-t rb:after:border-[#E8EBEF] rb:after:content-['']",
  'rb:max-sm:before:left-5 rb:max-sm:after:left-5 rb:max-sm:after:w-[7px]',
);

const SUBROW_NAME_CLASS =
  'rb:basis-auto rb:min-w-0 rb:shrink rb:whitespace-normal rb:leading-[18px] rb:[overflow-wrap:anywhere] rb:max-sm:overflow-hidden rb:max-sm:text-ellipsis rb:max-sm:whitespace-nowrap';

const WIKI_LINK_CLASS = clsx(
  SUBROW_NAME_CLASS,
  'rb:cursor-pointer rb:border-0 rb:bg-transparent rb:p-0 rb:text-left rb:[font:inherit] rb:text-primary-600 rb:hover:underline',
);

const TAG_CLASS = 'rb:shrink-0 rb:rounded-[3px] rb:px-[5px] rb:py-0 rb:text-[11px] rb:leading-4';
const WIKI_TAG_CLASS = `${TAG_CLASS} rb:bg-[#F1F2F4] rb:text-gray-600`;

const BATCH_LABEL_CLASS = 'rb:text-[11px] rb:leading-4 rb:text-gray-500 rb:whitespace-nowrap';

const POSTPROCESS_BUTTON_CLASS = clsx(
  ROW_CLASS,
  'rb:min-h-12 rb:w-full rb:cursor-pointer rb:border-0 rb:bg-white rb:py-0 rb:pl-0 rb:text-left rb:[font:inherit] rb:[color:inherit] rb:hover:bg-[#F7F8FA] rb:aria-expanded:bg-[#F7F8FA]',
);

const TABLE_HEAD_CLASS = clsx(
  ROW_CLASS,
  'rb:min-h-10 rb:border-b rb:border-[#E8EBEF] rb:text-[12px] rb:text-gray-600',
);

const TOTAL_ROW_CLASS = 'rb:border-b rb:border-[#E8EBEF] rb:bg-[#FAFBFC] rb:font-medium';

const SECTION_CLASS =
  'rb:[--label-width:360px] rb:border-y rb:border-[#E8EBEF] rb:text-[13px] rb:max-sm:[--label-width:185px] rb:max-sm:text-[12px]';

const QUESTIONS_CLASS = 'rb:py-1! rb:pr-4! rb:pl-[55px]! rb:max-sm:pl-[34px]!';
const QUESTION_LINE_CLASS =
  'rb:flex rb:items-baseline rb:gap-2 rb:py-[5px] rb:text-[13px] rb:leading-5 rb:text-gray-800 rb:[overflow-wrap:anywhere]';
const QUESTION_INDEX_CLASS = 'rb:shrink-0 rb:min-w-4 rb:text-right rb:text-gray-600 rb:tabular-nums';

/** Extend the tree connector through the FAQ question list and its divider. */
const CONNECTOR_EXTENDED_CLASS =
  "rb:relative rb:flow-root rb:before:absolute rb:before:top-0 rb:before:bottom-0 rb:before:left-[34px] rb:before:border-l rb:before:border-[#E8EBEF] rb:before:content-[''] "
  + 'rb:max-sm:before:left-5';

const FAQ_DIVIDER_CLASS =
  'rb:my-1! rb:ml-[55px]! rb:w-[calc(var(--label-width)-73px)]! '
  + 'rb:border-b rb:border-dashed rb:border-[#E8EBEF] '
  + 'rb:max-sm:ml-[34px]! rb:max-sm:w-[calc(var(--label-width)-34px)]!';

interface TraceTimelineProps {
  trace: DocumentTrace;
  t: TFunction;
  expanded: boolean;
  onToggleExpanded: () => void;
  onRetry: () => void;
  retrying?: boolean;
  canRetry?: boolean;
  onOpenWikiPage?: (pageId: string) => void;
}

/** Latest absolute end across documented total, stages, groups and items. */
const maxTimelineEndAt = (trace: DocumentTrace): number | undefined => {
  const ends: number[] = [];
  if (trace.endAtMs !== undefined) ends.push(trace.endAtMs);
  if (trace.originAtMs !== undefined && trace.totalMs !== undefined) {
    ends.push(trace.originAtMs + Math.max(trace.totalMs, 0));
  }
  trace.stages.forEach((stage) => {
    if (stage.endAtMs !== undefined) ends.push(stage.endAtMs);
    stage.groups.forEach((group) => {
      if (group.endAtMs !== undefined) ends.push(group.endAtMs);
      group.items.forEach((item) => {
        if (item.endAtMs !== undefined) ends.push(item.endAtMs);
      });
    });
  });
  return ends.length ? Math.max(...ends) : undefined;
};

const TraceTimeline = ({
  trace,
  t,
  expanded,
  onToggleExpanded,
  onRetry,
  retrying = false,
  canRetry = true,
  onOpenWikiPage,
}: TraceTimelineProps) => {
  const key = (name: string, params?: Record<string, string | number>) =>
    t(`knowledgeBase.documentTrace.${name}`, params ?? {});
  const statusText = (status: TraceRowStatus) => key(`status.${STATUS_KEYS[status]}`);
  const stageName = (stage: Pick<TraceStage, 'nameKey'>) => key(`stages.${stage.nameKey}`);
  const timelineEnd = maxTimelineEndAt(trace);
  const origin = trace.originAtMs ?? timelineEnd;
  const spanMs = origin !== undefined && timelineEnd !== undefined ? Math.max(timelineEnd - origin, 0) : undefined;
  const scale = spanMs ? 1000 * Math.ceil(spanMs / 1000) : undefined;

  const emptyStageText = (stage: Pick<TraceStage, 'status' | 'detailKey'>) => {
    if (stage.status === 'disabled') return key('multimodalDisabled');
    if (stage.status === 'unrecorded' && stage.detailKey) return key(stage.detailKey);
    return statusText(stage.status);
  };

  const gridlines = scale
    ? GRID_POSITIONS.map((position) => (
      <i key={position} className={GRIDLINE_CLASS} style={{ left: `${position * 25}%` }} />
    ))
    : null;

  const barStyle = (startAtMs?: number, endAtMs?: number) => {
    if (!scale || origin === undefined || startAtMs === undefined || endAtMs === undefined) return undefined;
    const startOffset = Math.max(startAtMs - origin, 0);
    const endOffset = Math.max(endAtMs - origin, startOffset);
    const left = Math.min(Math.max((startOffset / scale) * 100, 0), 100);
    const width = Math.min(((endOffset - startOffset) / scale) * 100, 100 - left);
    return { left: `${left}%`, width: `${Math.max(width, 0)}%` };
  };

  const tickLabels = scale
    ? GRID_POSITIONS.map((position) => formatTraceAxisDuration((scale * position) / 4))
    : [];

  const renderBarRow = (options: {
    key?: string;
    rowClassName?: string;
    status: TraceRowStatus;
    name: string;
    attemptCount?: number;
    startAtMs?: number;
    endAtMs?: number;
    durationMs?: number;
    emptyText: string;
    title: string;
    barClassName?: string;
    emptyClassName?: string;
  }) => {
    const style = barStyle(options.startAtMs, options.endAtMs);
    return (
      <div key={options.key} className={clsx(ROW_CLASS, 'rb:min-h-12', options.rowClassName)}>
        <Flex align="center" component="span" className={STAGE_CLASS}>
          <span className="rb:w-2.5 rb:shrink-0" aria-hidden="true" />
          <span className={DOT_CLASS} data-status={options.status} />
          <span className="rb:whitespace-nowrap">{options.name}</span>
          {options.attemptCount && options.attemptCount > 1 && (
            <span className="rb:shrink-0 rb:text-[11px] rb:text-gray-500">
              {key('attempt', { count: options.attemptCount })}
            </span>
          )}
          <span className={DURATION_CLASS}>{formatTraceDuration(options.durationMs)}</span>
        </Flex>
        <Flex align="center" component="span" className={TRACK_CLASS}>
          {gridlines}
          {style ? (
            <Tooltip title={options.title}>
              <span
                className={options.barClassName ?? BAR_CLASS}
                data-status={options.status}
                style={style}
              />
            </Tooltip>
          ) : (
            <span className={clsx(EMPTY_STAGE_BASE_CLASS, options.emptyClassName ?? 'rb:bg-white')}>
              {options.emptyText}
            </span>
          )}
        </Flex>
      </div>
    );
  };

  const renderOutputRow = (group: TraceOutputGroup, item?: TraceOutputItem, withDivider = false) => {
    const status = item?.status ?? group.status;
    const isWikiMap = Boolean(item?.isWikiMap);
    const title = isWikiMap
      ? key('outputs.wikiMap')
      : (item?.title ?? key(`outputs.${group.nameKey}`));
    const startAtMs = item?.startAtMs ?? group.startAtMs;
    const endAtMs = item?.endAtMs ?? group.endAtMs;
    const durationMs = item?.durationMs ?? group.durationMs;
    const style = barStyle(startAtMs, endAtMs);
    const durationText = formatTraceDuration(durationMs);
    const emptyLabel = statusText(status);
    const tagClass = WIKI_TAG_CLASS;
    const tagText = isWikiMap ? key('outputs.wikiMapTag') : key(`outputs.${group.tagKey}Tag`);
    const rowKey = item?.id ?? group.id;
    const hasBar = Boolean(style);
    const hint = item?.tooltipHintKey ? key(item.tooltipHintKey) : undefined;
    const titleTooltip = [title, emptyLabel, durationText, hint].filter(Boolean).join(' · ');
    const wikiPageId = !isWikiMap && group.id === 'wiki' && item?.status === 'completed' ? item.pageId : undefined;
    const canOpenWiki = Boolean(wikiPageId && onOpenWikiPage);
    return (
      <div
        key={rowKey}
        className={clsx(item?.isBatch && item.questions.length > 0 && CONNECTOR_EXTENDED_CLASS)}
      >
        <div className={SUBROW_CLASS} data-group={group.id}>
          <Flex align="center" component="span" className={SUBROW_STAGE_CLASS}>
            <span className={SUB_DOT_CLASS} data-status={status} />
            <span className={tagClass}>{tagText}</span>
            {canOpenWiki ? (
              <button
                type="button"
                className={WIKI_LINK_CLASS}
                title={title}
                aria-label={`${t('knowledgeBase.openWikiPage')} ${title}`}
                onClick={() => onOpenWikiPage?.(wikiPageId as string)}
              >
                {title}
              </button>
            ) : (
              <span className={SUBROW_NAME_CLASS} title={title}>{title}</span>
            )}
            {item?.isBatch ? (
              <span className="rb:ml-auto! rb:flex rb:shrink-0 rb:flex-col rb:items-end rb:leading-4">
                <span className={BATCH_LABEL_CLASS}>{key('outputs.batchLabel')}</span>
                <span className="rb:text-[12px] rb:text-gray-600 rb:tabular-nums">{durationText}</span>
              </span>
            ) : (
              <span className={DURATION_CLASS}>{durationText}</span>
            )}
          </Flex>
          <Flex align="center" component="span" className={TRACK_CLASS}>
            {gridlines}
            {hasBar ? (
              <Tooltip title={titleTooltip}>
                <span
                  className={SUB_BAR_CLASS}
                  data-status={status}
                  style={style}
                />
              </Tooltip>
            ) : (
              <span className={clsx(EMPTY_STAGE_BASE_CLASS, 'rb:bg-white')}>{emptyLabel}</span>
            )}
          </Flex>
        </div>
        {item?.isBatch && item.questions.length > 0 && (
          <ol className={QUESTIONS_CLASS} aria-label={key('outputs.questionsAriaLabel', { title })}>
            {item.questions.map((question, index) => (
              <li key={`${item.id}-q-${index}`} className={QUESTION_LINE_CLASS}>
                <span className={QUESTION_INDEX_CLASS}>{index + 1}.</span>
                <span className="rb:min-w-0 rb:flex-1">{question}</span>
              </li>
            ))}
          </ol>
        )}
        {item?.isBatch && item.questions.length > 0 && withDivider && (
          <div className={FAQ_DIVIDER_CLASS} />
        )}
      </div>
    );
  };

  const renderOutputs = (stage: TraceStage) => {
    const failedGroup = stage.groups.find((group) => group.status === 'failed' || group.status === 'partial_failed');
    const failureText = failedGroup?.message ?? failedGroup?.errorCode;
    const faqGroup = stage.groups.find((group) => group.id === 'faq');
    const faqItems = faqGroup?.items ?? [];
    const lastFaqItemId = faqItems.length > 1 ? faqItems[faqItems.length - 1].id : undefined;
    return (
      <>
        <div className="rb:bg-white" aria-label={key('outputsAriaLabel')}>
          {stage.groups.flatMap((group) => (
            group.items.length > 0
              ? group.items.map((item) => renderOutputRow(group, item, group.id === 'faq' && item.id !== lastFaqItemId))
              : [renderOutputRow(group)]
          ))}
        </div>
        {failureText && (
          <Flex
            align="center"
            justify="space-between"
            gap={12}
            className="rb:pr-4! rb:pb-2.5! rb:pl-13.75! rb:text-[12px] rb:leading-5 rb:max-sm:pl-8.5!"
          >
            <p className="rb:m-0! rb:text-[#C23C2C] rb:wrap-anywhere">{failureText}</p>
            {canRetry && <Button size="small" onClick={onRetry} loading={retrying}>{key('issue.retry')}</Button>}
          </Flex>
        )}
      </>
    );
  };

  const axisLabelClass = (index: number) => clsx(
    'rb:absolute rb:top-2.5 rb:whitespace-nowrap',
    index === 0
      ? 'rb:translate-x-0'
      : index === GRID_POSITIONS.length - 1
        ? 'rb:-translate-x-full'
        : 'rb:-translate-x-1/2',
    (index === 1 || index === 3) && 'rb:max-sm:hidden!',
  );

  return (
    <section className={SECTION_CLASS} aria-label={key('timelineAriaLabel')}>
      <div className={TABLE_HEAD_CLASS}>
        <Flex
          align="center"
          justify="space-between"
          component="span"
          className="rb:py-0! rb:pr-4.5! rb:pl-3!"
        >
          <span>{key('stageColumn')}</span>
          <span>{key('durationColumn')}</span>
        </Flex>
        <Flex
          align="center"
          component="span"
          aria-label={key('timelineAriaLabel')}
          className="rb:relative rb:ml-3! rb:tabular-nums rb:max-sm:ml-1! rb:max-sm:text-[11px]!"
        >
          {scale
            ? tickLabels.map((label, index) => (
              <span
                key={index}
                className={axisLabelClass(index)}
                style={{ left: `${GRID_POSITIONS[index] * 25}%` }}
              >
                {label}
              </span>
            ))
            : (
              <span className="rb:absolute rb:top-2.5 rb:left-0 rb:whitespace-nowrap">
                {key('statusColumn')}
              </span>
            )}
        </Flex>
      </div>

      {renderBarRow({
        rowClassName: TOTAL_ROW_CLASS,
        status: trace.rowStatus,
        name: key('totalStage'),
        startAtMs: origin,
        endAtMs: timelineEnd,
        durationMs: trace.totalMs,
        emptyText: key(`status.${trace.status}`),
        emptyClassName: 'rb:bg-[#FAFBFC]',
        title: `${key('totalStage')} · ${key(`status.${trace.status}`)} · ${formatTraceDuration(trace.totalMs)}`,
        barClassName: TOTAL_BAR_CLASS,
      })}

      {trace.stages.map((stage) => {
        const name = stageName(stage);
        const durationText = formatTraceDuration(stage.durationMs);
        if (stage.id !== 'postprocess') {
          return renderBarRow({
            key: stage.id,
            status: stage.status,
            name,
            attemptCount: stage.attemptCount,
            startAtMs: stage.startAtMs,
            endAtMs: stage.endAtMs,
            durationMs: stage.durationMs,
            emptyText: emptyStageText(stage),
            title: `${name} · ${statusText(stage.status)} · ${durationText}`,
          });
        }
        const stageBarStyle = barStyle(stage.startAtMs, stage.endAtMs);
        return (
          <div key={stage.id}>
            <button
              type="button"
              className={POSTPROCESS_BUTTON_CLASS}
              aria-expanded={expanded}
              aria-label={`${name}，${statusText(stage.status)}，${key('durationColumn')} ${durationText}`}
              onClick={onToggleExpanded}
            >
              <Flex align="center" component="span" className={STAGE_CLASS}>
                <Flex
                  align="center"
                  justify="center"
                  component="span"
                  className="rb:w-2.5! rb:shrink-0 rb:text-[10px] rb:text-gray-600"
                  aria-hidden="true"
                >
                  {expanded ? <CaretDownOutlined /> : <CaretRightOutlined />}
                </Flex>
                <span className={DOT_CLASS} data-status={stage.status} />
                <span className="rb:whitespace-nowrap">{name}</span>
                <span className={DURATION_CLASS}>{durationText}</span>
              </Flex>
              <Flex align="center" component="span" className={TRACK_CLASS}>
                {gridlines}
                {stageBarStyle ? (
                  <Tooltip title={`${name} · ${statusText(stage.status)} · ${durationText}`}>
                    <span className={BAR_CLASS} data-status={stage.status} style={stageBarStyle} />
                  </Tooltip>
                ) : (
                  <span className={clsx(EMPTY_STAGE_BASE_CLASS, 'rb:bg-white')}>
                    {emptyStageText(stage)}
                  </span>
                )}
              </Flex>
            </button>
            {expanded && renderOutputs(stage)}
          </div>
        );
      })}
    </section>
  );
};

export default TraceTimeline;
