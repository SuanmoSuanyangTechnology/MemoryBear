import { nodeLibrary } from '@/views/Workflow/constant'
import type { MemoryRetrieval } from '@/components/Chat/types'
import type { Timeline, TimelineStep } from '@/components/Chat/utils/timelineStream'

// Timeline data model now lives in the shared Chat stream module; re-export for
// backward-compatible imports while keeping the rendering helpers here.
export type { Timeline, TimelineStep, TimelineChatItem } from '@/components/Chat/utils/timelineStream'

/**
 * A long_term_memory tool step carrying a memory_retrieval call with a matching
 * seq/id should render the recall panel in place of the plain tool record, so
 * the recall content keeps its seq position even without stage frames.
 */
export const isMemoryStageStep = (step: TimelineStep, retrieval?: MemoryRetrieval): boolean => {
  if (step.type === 'text' || step.type === 'reasoning') return false
  return Boolean(retrieval?.tool_calls?.some(call => {
    if (call.name !== 'long_term_memory') return false
    // `seq` is the only key preserved in persisted records (step_id is dropped),
    // so prefer it; fall back to step_id for streaming, then name for single-call timelines.
    if (typeof call.seq === 'number') return call.seq === step.seq
    if (step.step_id && call.step_id) return call.step_id === step.step_id
    return step.name === 'long_term_memory' || step.node_name === 'long_term_memory'
  }))
}

export const nodeIconMap: Record<string, string> = Object.fromEntries(
  nodeLibrary.flatMap(category => category.nodes.map(node => [node.type, node.icon]))
)

const TOOL_NODE_TYPE_MAP: Record<string, string> = {
  knowledge_retrieval: 'knowledge-retrieval',
  skill: 'tool',
  web_search: 'tool',
}

const getNodeType = (step: TimelineStep) => {
  if (step.execution?.node_type) return step.execution.node_type
  if (step.type === 'agent') return 'agent'
  if (step.type === 'text' || step.type === 'reasoning') return undefined
  return TOOL_NODE_TYPE_MAP[step.name || ''] || 'tool'
}

const pickValue = (preferred: unknown, fallback: unknown) =>
  preferred === undefined || preferred === null || preferred === ''
    ? fallback
    : preferred

/** Index executions by node_id so a timeline step_id can find its matching node. */
const indexExecutions = (executions: Record<string, any>[]) => {
  const index = new Map<string, Record<string, any>>()
  executions.forEach(execution => {
    const nodeId = execution?.node_id
    if (nodeId && !index.has(nodeId)) index.set(nodeId, execution)
  })
  return index
}

/** Enrich timeline steps with matching node executions while keeping seq order. */
export const buildTimelineSteps = (timeline: Timeline, executions: Record<string, any>[] = []): Timeline => {
  const executionIndex = indexExecutions(executions)
  const steps = sortTimelineSteps(timeline.steps || []).map(step => {
    const execution = step.step_id ? executionIndex.get(step.step_id) : undefined
    const nodeType = getNodeType({ ...step, execution })
    return {
      ...step,
      execution,
      node_type: nodeType,
      node_name: pickValue(execution?.node_name, step.name) as string | undefined,
      icon: nodeType ? nodeIconMap[nodeType] : undefined,
    }
  })
  return { ...timeline, steps }
}

export const getStepContent = (step: TimelineStep) => {
  const executionContent = step.execution?.content || {}
  return {
    input: pickValue(executionContent.input, step.input),
    output: pickValue(executionContent.output, step.output),
    process: executionContent.process,
    error: pickValue(executionContent.error, step.error),
  }
}

export const getStepStatus = (step: TimelineStep) =>
  pickValue(step.execution?.status, step.status) as string | undefined

/** Sort timeline steps by seq while keeping missing-seq steps in their original order. */
export const sortTimelineSteps = (steps: TimelineStep[] = []): TimelineStep[] =>
  steps
    .map((step, index) => ({ step, index }))
    .sort((a, b) => (a.step.seq ?? a.index) - (b.step.seq ?? b.index))
    .map(({ step }) => step)

/**
 * Persisted timelines may keep only `length` for text/reasoning steps while
 * the body lives in `content` / `meta_data.reasoning_content`. Slice the text
 * back by UTF-16 offsets when all steps of a kind are missing their content.
 */
export const hydrateTimelineSteps = (
  timeline: Timeline,
  content?: string | null,
  reasoningContent?: string | null,
): Timeline => {
  const steps = timeline.steps || []
  if (!steps.length) return timeline

  const textSteps = steps.filter(step => step.type === 'text')
  const reasoningSteps = steps.filter(step => step.type === 'reasoning')
  const needsTextHydration = textSteps.length > 0 && textSteps.every(step => step.content === undefined)
  const needsReasoningHydration = reasoningSteps.length > 0 && reasoningSteps.every(step => step.content === undefined)
  if (!needsTextHydration && !needsReasoningHydration) return timeline

  const sortedSteps = sortTimelineSteps(steps)
  const textTotal = sortedSteps
    .filter(step => step.type === 'text')
    .reduce((total, step) => total + Number(step.length || 0), 0)
  const reasoningTotal = sortedSteps
    .filter(step => step.type === 'reasoning')
    .reduce((total, step) => total + Number(step.length || 0), 0)
  if (needsTextHydration && (typeof content !== 'string' || textTotal > content.length)) return timeline
  if (needsReasoningHydration && (typeof reasoningContent !== 'string' || reasoningTotal > reasoningContent.length)) {
    return timeline
  }

  let textOffset = 0
  let reasoningOffset = 0
  const hydratedSteps = sortedSteps.map(step => {
    if (step.type === 'text' && needsTextHydration) {
      const length = Number(step.length || 0)
      const text = (content || '').slice(textOffset, textOffset + length)
      textOffset += length
      return { ...step, content: text }
    }
    if (step.type === 'reasoning' && needsReasoningHydration) {
      const length = Number(step.length || 0)
      const text = (reasoningContent || '').slice(reasoningOffset, reasoningOffset + length)
      reasoningOffset += length
      return { ...step, content: text }
    }
    return step
  })
  return { ...timeline, steps: hydratedSteps }
}
