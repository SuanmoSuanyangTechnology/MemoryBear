import { type FC, type ReactNode, useState } from 'react'
import { Flex } from 'antd'
import { DownOutlined } from '@ant-design/icons'
import clsx from 'clsx'
import { useTranslation } from 'react-i18next'

import { getStepStatus, type TimelineStep } from '../utils/logTimeline'

interface TimelineToolGroupProps {
  /** Consecutive tool steps with no assistant text between them. */
  steps: TimelineStep[]
  /** Whether the model emitted body content after this batch. */
  hasFollowingContent: boolean
  /** Tool cards to reveal when expanded. */
  children: ReactNode
}

/** Total duration in ms, preferring the matched node execution timing. */
const getDurationMs = (steps: TimelineStep[]) =>
  steps.reduce((total, step) => {
    const executionTime = step.execution?.elapsed_time
    const value = typeof executionTime === 'number' ? executionTime : step.duration_ms
    return total + (typeof value === 'number' && Number.isFinite(value) ? value : 0)
  }, 0)

const formatDuration = (ms: number) => {
  if (ms <= 0) return ''
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`
}

/** Collapsible summary of one uninterrupted batch of tool calls. */
const TimelineToolGroup: FC<TimelineToolGroupProps> = ({ steps, hasFollowingContent, children }) => {
  const { t } = useTranslation()
  const [manualExpanded, setManualExpanded] = useState<boolean | null>(null)
  const hasRunningStep = steps.some(step => ['running', 'pending'].includes(getStepStatus(step) || ''))
  // Keep the calls visible while they run and until the model replies; only
  // content emitted after the batch folds it into the summary line.
  const expanded = manualExpanded ?? (hasRunningStep || !hasFollowingContent)

  const resolveToolName = (step: TimelineStep) => {
    const name = step.node_name || step.name || ''
    return name
  }

  const counts = new Map<string, number>()
  steps.forEach(step => {
    const label = resolveToolName(step)
    counts.set(label, (counts.get(label) || 0) + 1)
  })
  const summary = Array.from(counts, ([label, count]) => count > 1 ? `${label} ×${count}` : label).join(' · ')
  const duration = formatDuration(getDurationMs(steps))
  const title = t('workflow.timelineToolCallsTitle', { count: steps.length })

  return (
    <div className="rb:mb-4">
      <button
        type="button"
        aria-expanded={expanded}
        aria-label={title}
        onClick={() => setManualExpanded(!expanded)}
        className={clsx(
          'rb:w-full rb:cursor-pointer rb:rounded-xl rb:border rb:border-solid rb:bg-white rb:px-3! rb:py-2! rb:text-left rb:text-[12px]',
          expanded ? 'rb:border-blue-500' : 'rb:border-gray-200',
          'rb:hover:bg-blue-50',
        )}
      >
        <Flex align="center" justify="space-between" gap={12}>
          <Flex align="center" gap={8} className="rb:min-w-0! rb:flex-1!">
            <DownOutlined
              className={clsx('rb:shrink-0 rb:text-[10px] rb:text-gray-600 rb:transition-transform', {
                'rb:-rotate-90': !expanded,
              })}
            />
            <span className="rb:shrink-0 rb:font-medium rb:text-gray-800">{title}</span>
            {summary && <span className="rb:truncate rb:text-gray-500" title={summary}>{summary}</span>}
          </Flex>
          <Flex align="center" gap={8} className="rb:shrink-0 rb:text-gray-500">
            {duration && <span>{duration}</span>}
            <span>{t('application.items', { count: steps.length })}</span>
          </Flex>
        </Flex>
      </button>
      {expanded && <div className="rb:mt-1 rb:pl-3">{children}</div>}
    </div>
  )
}

export default TimelineToolGroup
