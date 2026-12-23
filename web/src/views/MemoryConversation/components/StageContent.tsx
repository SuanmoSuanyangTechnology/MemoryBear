import { useState, type FC } from 'react'
import { useTranslation } from 'react-i18next'
import { Flex } from 'antd'

import type { LogItem } from '../types'
import type { MemoryStageKey } from '../constants'
import CodeBlock from '@/components/Markdown/CodeBlock'
import CopyBtn from '@/components/Markdown/CopyBtn'
import Tag from '@/components/Tag'
import ScoreMergeContent from './ScoreMergeContent'
import UserMetadataContent from './UserMetadataContent'
import HybridRetrievalContent from './HybridRetrievalContent'
import CommunityStageContent from './CommunityStageContent'
import Markdown from '@/components/Markdown'

interface StageContentProps {
  stage: MemoryStageKey
  log: LogItem
  agentContext?: string
}

type RecordValue = Record<string, unknown>

const asRecord = (value: unknown): RecordValue => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return {}
  }
  return value as RecordValue
}

const getResultStages = (value: unknown): string[] => {
  const results = Array.isArray(value) ? value : [value]

  return results.flatMap(result => {
    const stage = asRecord(result).stage
    const stages = Array.isArray(stage) ? stage : [stage]
    return stages.filter((item): item is string => (
      typeof item === 'string' && Boolean(item.trim())
    ))
  })
}

const getData = (log: LogItem) => ({
  ...asRecord(log.data),
  ...asRecord(log.result),
  ...asRecord(log.input),
  ...log,
})

const firstValue = (source: RecordValue, keys: string[]) => {
  for (const key of keys) {
    const value = source[key]
    if (value !== undefined && value !== null && value !== '') {
      return value
    }
  }
  return undefined
}

const textValue = (value: unknown, fallback = '—'): string => {
  if (value === undefined || value === null || value === '') {
    return fallback
  }
  if (typeof value === 'string') {
    return value
  }
  if (Array.isArray(value)) {
    return value.map(item => textValue(item)).join('、')
  }
  if (typeof value === 'object') {
    return JSON.stringify(value, null, 2)
  }
  return String(value)
}

const RequestModeContent: FC<{ log: LogItem }> = ({ log }) => {
  const { t } = useTranslation()
  const data = getData(log)
  const searchSwitch = textValue(
    firstValue(data, ['search_switch', 'searchSwitch', 'mode']),
    '2',
  )
  const modeKey = searchSwitch === '6'
    ? 'community'
    : searchSwitch === '2'
    ? 'quick'
    : searchSwitch === '5'
      ? 'express'
      : searchSwitch === '0'
        ? 'deep'
        : 'normal'
  const request = asRecord(log.input)
  const requestFields = Object.keys(request).length
    ? request
    : Object.fromEntries(
        ['message', 'end_user_id', 'search_switch', 'session_id']
          .filter(key => data[key] !== undefined)
          .map(key => [key, data[key]]),
      )

  return (
    <Flex vertical gap={10}>
      <div className="rb:rounded-lg rb:bg-gray-100 rb:py-2.5 rb:px-3">
        <Flex align="center" justify="space-between" gap={8}>
          <p className="rb:text-[12px] rb:font-medium rb:text-gray-900">
            {t(`memoryConversation.requestMode.${modeKey}`)}
          </p>
          <Flex align="center" className="rb:shrink-0 rb:rounded-sm rb:bg-primary-600 rb:h-4 rb:px-1! rb:text-[12px] rb:text-white">
            search_switch={searchSwitch}
          </Flex>
        </Flex>
        <p className="rb:mt-2! rb:text-[12px] rb:text-gray-600">
          {t(`memoryConversation.requestMode.${modeKey}Desc`)}
        </p>
      </div>
      <div>
        <p className="rb:mt-2.5 rb:mb-1 rb:text-[10px] rb:text-gray-600">
          {t('memoryConversation.requestMode.requestFields')}
        </p>
        <CodeBlock
          size="small"
          background="#F6F6F6"
          needCopy={false}
          value={JSON.stringify(requestFields, null, 2)}
        />
      </div>
    </Flex>
  )
}

const QueryPreprocessContent: FC<{ log: LogItem }> = ({ log }) => {
  const { t } = useTranslation()
  const data = getData(log)
  const original = firstValue(
    data,
    ['original_query', 'raw_query', 'query', 'message', 'input'],
  )
  const result = firstValue(
    data,
    ['processed_query', 'rewritten_query', 'normalized_query', 'result'],
  )
  const results = Array.isArray(result) ? result : [result ?? original]
  const willSplit = data.will_split

  return (
    <Flex vertical gap={10} className="rb:text-[12px] rb:leading-4">
      <div>
        <Flex align="center" justify="space-between" gap={8}>
          <p className="rb:mt-0.5 rb:text-gray-500">
            {t('memoryConversation.queryPreprocess.original')}
          </p>
          {typeof willSplit === 'boolean' && (
            <Tag
              size="small"
              variant="borderless"
              color={willSplit ? 'processing' : 'default'}
            >
              {t(willSplit
                ? 'memoryConversation.queryPreprocess.willSplit'
                : 'memoryConversation.queryPreprocess.noSplit')}
            </Tag>
          )}
        </Flex>
        <p className="rb:text-gray-900 rb:wrap-break-word">
          {textValue(original)}
        </p>
      </div>
      <div>
        <p className="rb:mb-0.5 rb:text-gray-500">
          {t('memoryConversation.queryPreprocess.result')}
        </p>
        <Flex wrap gap={6}>
          {results.map((item, index) => (
            <span
              className="rb:inline-block rb:rounded-md rb:bg-[#ECF2FE] rb:px-2 rb:py-1 rb:wrap-break-word"
              key={`${textValue(item)}-${index}`}
            >
              {textValue(item, textValue(original))}
            </span>
          ))}
        </Flex>
      </div>
    </Flex>
  )
}

const ProblemSplitContent: FC<{ log: LogItem }> = ({ log }) => {
  const { t } = useTranslation()
  const data = getData(log)
  const rawQuestions = firstValue(data, ['questions', 'result'])
  const values = Array.isArray(rawQuestions) ? rawQuestions : [rawQuestions]
  const questions = values
    .map(item => (
      typeof item === 'string'
        ? item
        : firstValue(asRecord(item), ['question', 'content'])
    ))
    .filter((item): item is string => (
      typeof item === 'string' && Boolean(item.trim())
    ))

  const original = firstValue(
    data,
    ['original_query', 'raw_query', 'query', 'message', 'input'],
  )

  return (
    <Flex vertical gap={10}>
      <div>
        <p className="rb:mb-0.5 rb:text-gray-500">
          {t('memoryConversation.queryPreprocess.original')}
        </p>
        <p className="rb:text-gray-900">
          {textValue(original)}
        </p>
      </div>
      <div>
        <p className="rb:mb-0.5 rb:text-gray-500">
          {t('memoryConversation.queryPreprocess.result')}
        </p>
        <Flex wrap gap={6}>
          {(questions.length ? questions : ['—']).map((question, index) => (
            <span
              className="rb:inline-block rb:rounded-md rb:bg-[#ECF2FE] rb:px-2 rb:py-1"
              key={`${question}-${index}`}
            >
              {question}
            </span>
          ))}
        </Flex>
      </div>
    </Flex>
  )
}

const SectionLabel: FC<{ children: React.ReactNode }> = ({ children }) => (
  <p className="rb:mb-1 rb:text-[11px] rb:leading-4 rb:text-gray-600">
    {children}
  </p>
)

const FinalAnswerContent: FC<{ log: LogItem; agentContext?: string }> = ({ log, agentContext }) => {
  const { t } = useTranslation()
  const data = getData(log)
  const [showRaw, setShowRaw] = useState(false)
  const resultStages = getResultStages(data.result)
  const stages = resultStages.length ? resultStages : getResultStages(log.data)
  const rawContext = agentContext
    ?? (typeof data.result === 'string' && data.result.trim() ? data.result : undefined)
  const context = rawContext
    ? rawContext
        .replace(/&lt;/g, '<')
        .replace(/&gt;/g, '>')
        .replace(/&quot;/g, '"')
        .replace(/&#x27;/g, "'")
        .replace(/&#39;/g, "'")
        .replace(/&amp;/g, '&')
    : undefined
  const rawResult = Array.isArray(data.raw_result) ? data.raw_result : []
  const rawIntermediateOutputs = Array.isArray(data.raw_intermediate_outputs)
    ? data.raw_intermediate_outputs.map(asRecord)
    : []
  const answer = firstValue(data, ['answer', 'content'])

  return (
    <Flex vertical gap={12}>
      {rawIntermediateOutputs.length > 0 && (
        <div>
          <SectionLabel>
            {t('memoryConversation.finalAnswer.intermediate')}
          </SectionLabel>
          <Flex gap={6} wrap>
            {rawIntermediateOutputs.map((item, index) => (
              <Tag
                size="small"
                variant="borderless"
                color="default"
                key={`${textValue(item.type, 'output')}-${index}`}
              >
                {textValue(item.title ?? item.type, 'output')}
                {Array.isArray(item.data) ? ` · ${item.data.length}` : ''}
                {item.total !== undefined ? ` · ${textValue(item.total)}` : ''}
              </Tag>
            ))}
          </Flex>
        </div>
      )}
      {stages.length > 0 && (
        <div>
          <p className="rb:mb-1 rb:text-[12px] rb:leading-4.5 rb:text-gray-600">
            {t('memoryConversation.finalAnswer.intermediate')}
          </p>
          <Flex gap={8} wrap>
            {stages.map((stage, index) => (
              <span
                className="rb:rounded-md rb:border rb:border-dashed rb:border-gray-200 rb:px-2 rb:py-1 rb:text-[12px] rb:text-gray-600"
                key={`${stage}-${index}`}
              >
                {stage}
              </span>
            ))}
          </Flex>
        </div>
      )}
      {context && (
        <div>
          <Flex align="center" justify="space-between" gap={8} className="rb:mb-1!">
            <div className="rb:min-w-0">
              <p className="rb:text-[12px] rb:font-medium rb:leading-4.5 rb:text-gray-900">
                {t('memoryConversation.finalAnswer.agentContext')}
              </p>
              <p className="rb:text-[10px] rb:leading-4 rb:text-gray-500">
                {t('memoryConversation.finalAnswer.agentContextDesc')}
                {' · '}
                {t('memoryConversation.finalAnswer.agentContextChars', { count: context.length })}
              </p>
            </div>
            <CopyBtn value={context} className="rb:shrink-0!" />
          </Flex>
          <div className="rb:max-h-60 rb:overflow-auto rb:whitespace-pre-wrap rb:wrap-break-word rb:rounded-lg rb:border rb:border-gray-200 rb:bg-white rb:p-2.5 rb:text-[11px] rb:leading-5 rb:text-gray-800">
            {context}
          </div>
        </div>
      )}
      {rawResult.length > 0 && (
        <div>
          <Flex align="center" justify="space-between" gap={8} className="rb:mb-1!">
            <SectionLabel>
              {t('memoryConversation.finalAnswer.rawResult')}
              {' · '}
              {t('memoryConversation.finalAnswer.rawResultCount', { count: rawResult.length })}
            </SectionLabel>
            <button
              type="button"
              className="rb:cursor-pointer rb:border-0 rb:bg-transparent rb:p-0 rb:text-[11px] rb:text-blue-500"
              onClick={() => setShowRaw(previous => !previous)}
            >
              {t(showRaw ? 'memoryConversation.collapseRaw' : 'memoryConversation.expandRaw')}
            </button>
          </Flex>
          {showRaw && (
            <div className="rb:rounded-lg rb:border rb:border-gray-200 rb:overflow-hidden">
              <CodeBlock
                size="small"
                background="#FFFFFF"
                needCopy
                value={JSON.stringify(rawResult, null, 2)}
              />
            </div>
          )}
        </div>
      )}
      <div>
        <p className="rb:mb-2 rb:text-[12px] rb:leading-4.5 rb:text-gray-600">
          {t('memoryConversation.finalAnswer.answer')}
        </p>
        <p className="rb:text-[12px] rb:leading-4.5 rb:text-gray-900">
          <Markdown content={textValue(answer)} />
        </p>
      </div>
    </Flex>
  )
}

const StageContent: FC<StageContentProps> = ({ stage, log, agentContext }) => {
  if (stage.startsWith('community')) return <CommunityStageContent stage={stage} log={log} />
  if (stage === 'requestMode') return <RequestModeContent log={log} />
  if (stage === 'queryPreprocess') return <QueryPreprocessContent log={log} />
  if (stage === 'problemSplit') return <ProblemSplitContent log={log} />
  if (stage === 'userMetadata') return <UserMetadataContent log={log} />
  if (stage === 'hybridRetrieval') return <HybridRetrievalContent log={log} />
  if (stage === 'scoreMerge') return <ScoreMergeContent log={log} />
  if (stage === 'finalAnswer') return <FinalAnswerContent log={log} agentContext={agentContext} />
  return null
}

export default StageContent
