import { type FC, type ReactNode, useState } from 'react'
import { Flex } from 'antd'
import clsx from 'clsx'
import { useTranslation } from 'react-i18next'

import Markdown from '@/components/Markdown'
import type { MemoryRetrieval } from '@/components/Chat/types'
import MemoryRecall from '@/components/Chat/MemoryRecall'
import TimelineToolGroup from './TimelineToolGroup'
import RuntimeNodeList from '@/views/Workflow/components/Chat/RuntimeNodeList'
import {
  getStepContent,
  getStepStatus,
  isMemoryStageStep,
  nodeIconMap,
  sortTimelineSteps,
  type TimelineChatItem,
  type TimelineStep,
} from '../utils/logTimeline'

/** Convert a timeline step (and its matched execution) into a Runtime node card. */
const toRuntimeNode = (step: TimelineStep) => {
  const execution = step.execution || {}
  const content = getStepContent(step)
  const cycleItems = execution.cycle_items
  const nodeType = step.node_type || execution.node_type || (step.type === 'agent' ? 'agent' : 'tool')

  return {
    ...execution,
    node_id: step.step_id || execution.node_id || `timeline-${step.seq}`,
    node_type: nodeType,
    node_name: step.node_name || step.name || step.step_id,
    icon: step.icon || execution.icon || nodeIconMap[nodeType],
    status: getStepStatus(step) || execution.status || 'completed',
    elapsed_time: typeof execution.elapsed_time === 'number' ? execution.elapsed_time : step.duration_ms,
    agent_log: step.agent_log || execution.agent_log,
    content,
    ...(Array.isArray(cycleItems) && cycleItems.length > 0
      ? {
        subContent: cycleItems.map(({ input, output, error, process, ...node }: any) => ({
          ...node,
          content: { input, output, process, error },
        })),
      }
      : {}),
  }
}

type TimelineBlock =
  | { kind: 'single'; step: TimelineStep }
  | { kind: 'tools'; steps: TimelineStep[]; hasFollowingContent: boolean }

/** Persisted text/reasoning steps may carry only `length` when hydration did not fill `content`. */
const hasTextContent = (step: TimelineStep) =>
  Boolean(step.content?.trim()) || (typeof step.length === 'number' && step.length > 0)

/**
 * Split the ordered steps into standalone cards and batches of consecutive tool
 * calls. Text and reasoning segments end a batch; agent cards and memory recall
 * panels keep their own place in the timeline. Each batch also records whether
 * body content appears after it, which decides when it may fold.
 */
const buildTimelineBlocks = (steps: TimelineStep[], retrieval?: MemoryRetrieval): TimelineBlock[] => {
  const blocks: TimelineBlock[] = []
  let pendingTools: TimelineStep[] = []

  const flushTools = () => {
    if (pendingTools.length === 0) return
    blocks.push(pendingTools.length > 1
      ? { kind: 'tools', steps: pendingTools, hasFollowingContent: false }
      : { kind: 'single', step: pendingTools[0] })
    pendingTools = []
  }

  steps.forEach(step => {
    if (step.type === 'text' || step.type === 'reasoning' || step.type === 'agent' || isMemoryStageStep(step, retrieval)) {
      flushTools()
      blocks.push({ kind: 'single', step })
      return
    }
    pendingTools.push(step)
  })
  flushTools()

  // Walking backwards lets every batch know whether the model replied afterwards.
  let hasFollowingContent = false
  for (let index = blocks.length - 1; index >= 0; index--) {
    const block = blocks[index]
    if (block.kind === 'tools') {
      block.hasFollowingContent = hasFollowingContent
    } else if (block.step.type === 'text' && hasTextContent(block.step)) {
      hasFollowingContent = true
    }
  }
  return blocks
}

interface LogDetailTimelineProps {
  item: TimelineChatItem
  source: string
  isStreaming?: boolean
}

/** Collapsible deep-thinking block for one reasoning segment in the timeline. */
const ReasoningStep: FC<{ content: string; label: string; expanded: boolean; onToggle: () => void }> = ({
  content,
  label,
  expanded,
  onToggle,
}) => (
  <div className={clsx('rb:mb-2 rb-border rb:rounded-xl rb:px-4 rb:pt-2 rb:bg-white', {
    'rb:hover:bg-gray-100 rb:w-64': !expanded,
  })}>
    <Flex align="center" justify="space-between" className="rb:font-medium rb:pb-2! rb:text-[12px]">
      <span>{label}</span>
      <Flex
        align="center"
        justify="center"
        className={clsx('rb:size-6.5 rb:cursor-pointer rb-border rb:rounded-lg', {
          'rb:hover:bg-gray-100!': expanded,
        })}
        onClick={onToggle}
      >
        <div
          className={clsx('rb:size-4 rb:bg-cover', {
            'rb:bg-[url("@/assets/images/conversation/compress.svg")]': expanded,
            'rb:bg-[url("@/assets/images/conversation/expand.svg")]': !expanded,
          })}
        />
      </Flex>
    </Flex>
    {expanded && (
      <Markdown content={content} className="rb:text-gray-600 rb:text-[12px]" />
    )}
  </div>
)

/** Renders one assistant message as ordered text chunks and runtime tool / agent steps. */
const LogDetailTimeline: FC<LogDetailTimelineProps> = ({ item, source, isStreaming = false }) => {
  const { t } = useTranslation()
  const steps = sortTimelineSteps(item.timeline?.steps || [])
  const retrieval = item.meta_data?.memory_retrieval
  const blocks = buildTimelineBlocks(steps, retrieval)
  const [expandedReasoning, setExpandedReasoning] = useState<Set<string>>(new Set())
  const [toggledReasoning, setToggledReasoning] = useState<Set<string>>(new Set())

  const hasTextStep = steps.some(step => step.type === 'text')
  const isReasoningExpanded = (key: string, hasTextAfter: boolean) => {
    if (toggledReasoning.has(key)) return expandedReasoning.has(key)
    return !hasTextAfter
  }
  const toggleReasoning = (key: string) => {
    setToggledReasoning(prev => new Set(prev).add(key))
    setExpandedReasoning(prev => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  const renderStep = (step: TimelineStep, grouped = false): ReactNode => {
    const key = `step-${step.seq}`
    if (step.type === 'text') {
      return (
        <div key={key} className="rb:leading-6">
          <Markdown content={step.content || ''} />
        </div>
      )
    }
    if (step.type === 'reasoning') {
      const reasoningKey = `reasoning-${step.seq}`
      return (
        <ReasoningStep
          key={key}
          content={step.content || ''}
          label={t('memoryConversation.reasoning_content')}
          expanded={isReasoningExpanded(reasoningKey, hasTextStep)}
          onToggle={() => toggleReasoning(reasoningKey)}
        />
      )
    }
    // long_term_memory carrying memory_stage frames: show the recall panel
    // at the tool step's position instead of its execution record.
    const recall = isMemoryStageStep(step, retrieval) ? retrieval : undefined
    if (recall) {
      return (
        <MemoryRecall
          key={key}
          retrieval={recall}
          assistantContent={item.content}
          isStreaming={isStreaming}
          stepId={step.step_id}
          stepSeq={step.seq}
          className="rb:mb-0!"
        />
      )
    }
    return (
      <RuntimeNodeList
        key={key}
        source={source}
        list={[toRuntimeNode(step)]}
        showIcon
        outlined
        grouped={grouped}
        showLlmDetail={true}
      />
    )
  }

  return (
    <Flex vertical gap={4}>
      {blocks.map(block => {
        if (block.kind === 'single') return renderStep(block.step)
        return (
          <TimelineToolGroup
            key={`tools-${block.steps[0].seq}`}
            steps={block.steps}
            hasFollowingContent={block.hasFollowingContent}
          >
            {block.steps.map(step => renderStep(step, true))}
          </TimelineToolGroup>
        )
      })}
      {item.error && typeof item.error === 'string' && (
        <div className="rb:text-red-500">
          {item.error}
        </div>
      )}
      {item.timeline?.truncated && (
        <div className="rb:text-[12px] rb:text-gray-500">
          {t('workflow.timelineTruncated', { defaultValue: '步骤过多，部分步骤已省略' })}
        </div>
      )}
    </Flex>
  )
}

export default LogDetailTimeline
