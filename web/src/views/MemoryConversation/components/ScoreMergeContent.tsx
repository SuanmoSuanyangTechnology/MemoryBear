import type { FC, ReactNode } from 'react'
import { Flex, Tooltip } from 'antd'
import { useTranslation } from 'react-i18next'

import Tag from '@/components/Tag'
import ScoreBreakdown from './ScoreBreakdown'
import type { LogItem } from '../types'

type RecordValue = Record<string, unknown>

const asRecord = (value: unknown): RecordValue => (
  value && typeof value === 'object' && !Array.isArray(value)
    ? value as RecordValue
    : {}
)

const firstValue = (source: RecordValue, keys: string[]) => {
  for (const key of keys) {
    const value = source[key]
    if (value !== undefined && value !== null && value !== '') return value
  }
  return undefined
}

const textValue = (value: unknown, fallback = '—'): string => {
  if (value === undefined || value === null || value === '') return fallback
  if (typeof value === 'string') return value
  if (Array.isArray(value)) return value.map(item => textValue(item)).join('、')
  if (typeof value === 'object') return JSON.stringify(value, null, 2)
  return String(value)
}

const formatScore = (value: unknown, fallback = '—'): string => {
  if (typeof value === 'number' && Number.isFinite(value)) return value.toFixed(3)
  if (typeof value === 'string' && value.trim() && Number.isFinite(Number(value))) {
    return Number(value).toFixed(3)
  }
  return textValue(value, fallback)
}

const SourceLine: FC<{ children: ReactNode }> = ({ children }) => (
  <p className="rb:text-[10px] rb:leading-4 rb:text-gray-600">
    {children}
  </p>
)

const DiagnosticChip: FC<{ label: string; value: string }> = ({ label, value }) => (
  <span className="rb:inline-flex rb:items-center rb:gap-1 rb:rounded-md rb:border rb:border-gray-200 rb:bg-white rb:px-1.5 rb:py-0.5 rb:text-[10px] rb:leading-4 rb:text-gray-700">
    <span className="rb:text-gray-500">{label}</span>
    <span className="rb:font-medium rb:text-gray-900">{value}</span>
  </span>
)

const ResultItem: FC<{ item: RecordValue; index: number }> = ({ item, index }) => {
  const { t } = useTranslation()
  const hitSource = asRecord(item.hit_source)
  const id = item.memory_id ?? item.node_id ?? item.id ?? hitSource.node_id ?? '—'
  const source = item.source ?? hitSource.node_type ?? item.memory_type ?? '—'
  const query = item.query ?? hitSource.matched_queries ?? ''
  const rank = item.rank ?? index + 1
  const retrievalType = t(`memoryConversation.scoreMerge.${String(item.retrieval_type ?? '')}Badge`, {
    defaultValue: textValue(item.retrieval_type),
  })
  const matchedQueries = Array.isArray(hitSource.matched_queries)
    ? hitSource.matched_queries.filter((value): value is string => (
      typeof value === 'string' && Boolean(value.trim())
    ))
    : typeof hitSource.matched_queries === 'string' && hitSource.matched_queries
      ? [hitSource.matched_queries]
      : []
  const file = asRecord(item.file)
  const hasDiagnostics = (item.rerank_score !== undefined && item.rerank_score !== null)
    || item.rank_basis !== undefined
    || hitSource.backend !== undefined
    || matchedQueries.length > 0

  return (
    <div className="rb:w-full">
      <Flex align="center" justify="space-between" gap={16} className="rb:mb-2!">
        <Flex align="center" gap={8} className="rb:min-w-0 rb:flex-1!">
          <Flex
            align="center"
            justify="center"
            className="rb:size-5 rb:shrink-0 rb:rounded-md rb:bg-primary-600 rb:font-medium rb:text-white"
          >
            {rank as string}
          </Flex>
          <Tooltip title={String(id)}>
            <p className="rb:overflow-hidden rb:text-xs rb:font-medium rb:text-ellipsis rb:whitespace-nowrap">
              {String(id)}
            </p>
          </Tooltip>
        </Flex>
        <Flex align="center" gap={4} className="rb:shrink-0">
          {item.memory_type !== undefined && (
            <Tag size="small" variant="borderless">
              {textValue(item.memory_type)}
            </Tag>
          )}
          <Tag size="small" variant="borderless" className="rb:shrink-0!">
            {retrievalType}
          </Tag>
        </Flex>
      </Flex>
      <p className="rb:whitespace-pre-wrap rb:wrap-break-word rb:text-[11px] rb:leading-5 rb:text-gray-600">
        {textValue(item.content ?? item.text)}
      </p>
      <ScoreBreakdown data={{ ...item, rank }} />
      {hasDiagnostics && (
        <Flex vertical gap={6} className="rb:mb-2!">
          <Flex wrap gap={4}>
            {item.rerank_score !== undefined && item.rerank_score !== null && (
              <DiagnosticChip
                label={t('memoryConversation.scoreMerge.rerankScore')}
                value={formatScore(item.rerank_score)}
              />
            )}
            {item.rank_basis !== undefined && item.rank_basis !== null && (
              <DiagnosticChip
                label={t('memoryConversation.scoreMerge.rankBasis')}
                value={textValue(item.rank_basis)}
              />
            )}
            {hitSource.backend !== undefined && (
              <DiagnosticChip
                label={t('memoryConversation.scoreMerge.backend')}
                value={textValue(hitSource.backend)}
              />
            )}
            {hitSource.node_type !== undefined && (
              <DiagnosticChip
                label={t('memoryConversation.scoreMerge.nodeType')}
                value={textValue(hitSource.node_type)}
              />
            )}
          </Flex>
          {matchedQueries.length > 0 && (
            <Flex wrap gap={4} align="center">
              <span className="rb:text-[10px] rb:text-gray-500">
                {t('memoryConversation.scoreMerge.matchedQueries')}
              </span>
              {matchedQueries.map((matchedQuery, queryIndex) => (
                <span
                  className="rb:rounded-md rb:bg-[#ECF2FE] rb:px-1.5 rb:py-0.5 rb:text-[10px] rb:leading-4 rb:text-blue-500 rb:wrap-break-word"
                  key={`${matchedQuery}-${queryIndex}`}
                >
                  {matchedQuery}
                </span>
              ))}
            </Flex>
          )}
        </Flex>
      )}
      {Object.keys(file).length > 0 && (
        <div className="rb:mb-2 rb:rounded-lg rb:border rb:border-gray-200 rb:bg-white rb:p-2">
          {[file.file_name, file.file_type].filter(Boolean).length > 0 && (
            <p className="rb:text-[11px] rb:leading-4 rb:text-gray-700 rb:break-all">
              {[file.file_name, file.file_type].filter(Boolean).map(value => textValue(value)).join(' · ')}
            </p>
          )}
          {Boolean(file.file_path) && (
            <p className="rb:mt-0.5 rb:text-[10px] rb:leading-4 rb:text-gray-500 rb:break-all">
              {textValue(file.file_path)}
            </p>
          )}
        </div>
      )}
      <SourceLine>
        {t('memoryConversation.scoreMerge.source', {
          id: String(id),
          source: String(source),
          query: textValue(query, ''),
        })}
      </SourceLine>
    </div>
  )
}

const ScoreMergeContent: FC<{ log: LogItem }> = ({ log }) => {
  const { t } = useTranslation()
  const data = {
    ...asRecord(log.data),
    ...asRecord(log.result),
    ...log,
  }
  const raw = firstValue(data, ['items', 'raw_result', 'results', 'memories', 'retrieval_results'])
  const items = Array.isArray(raw) ? raw.map(asRecord) : []
  const duration = firstValue(data, ['duration_ms'])
  const status = log.status ?? (typeof data.status === 'string' ? data.status : undefined)

  return (
    <Flex vertical gap={12}>
      <Flex wrap align="center" gap={6}>
        <Tag
          size="small"
          variant="borderless"
          color={status === 'failed' ? 'error' : 'processing'}
        >
          {t('memoryConversation.scoreMerge.candidateCount', { count: items.length })}
        </Tag>
        {duration !== undefined && (
          <span className="rb:rounded-md rb:border rb:border-gray-200 rb:bg-white rb:px-2 rb:py-0.5 rb:text-[11px] rb:leading-4 rb:text-gray-600">
            {t('memoryConversation.scoreMerge.duration', { duration: textValue(duration) })}
          </span>
        )}
      </Flex>
      {items.length === 0 ? (
        <p className="rb:rounded-lg rb:bg-gray-100 rb:p-2.5 rb:text-[11px] rb:text-gray-500">
          {t('memoryConversation.scoreMerge.noItems')}
        </p>
      ) : (
        <Flex vertical gap={16}>
          {items.map((item, index) => (
            <div
              className="rb:not-last:border-b rb:not-last:border-b-gray-200 rb:not-last:pb-4"
              key={String(item.memory_id ?? item.id ?? item.node_id ?? index)}
            >
              <ResultItem item={item} index={index} />
            </div>
          ))}
        </Flex>
      )}
    </Flex>
  )
}

export default ScoreMergeContent
