import type { FC } from 'react'
import { Flex } from 'antd'
import { useTranslation } from 'react-i18next'

import Tag from '@/components/Tag'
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

const MEMORY_TYPES = ['profile', 'fact', 'entity', 'summary', 'file']

const getMemoryType = (value: unknown) => {
  const normalized = typeof value === 'string' ? value.trim().toLowerCase() : ''
  return MEMORY_TYPES.includes(normalized) ? normalized : 'unknown'
}

const MetricBlock: FC<{ label: string; value: string }> = ({ label, value }) => (
  <div className="rb:min-w-0 rb:flex-1 rb:rounded-lg rb:bg-gray-100 rb:px-2 rb:py-1.5">
    <p className="rb:text-[12px] rb:font-semibold rb:leading-5 rb:text-gray-900">
      {value}
    </p>
    <p className="rb:mt-0.5 rb:text-[10px] rb:leading-3.5 rb:text-gray-600">
      {label}
    </p>
  </div>
)

const MemoryFileInfo: FC<{ file: RecordValue }> = ({ file }) => {
  const { t } = useTranslation()
  const entries = [
    { label: t('memoryConversation.hybridRetrieval.fileName'), value: file.file_name },
    { label: t('memoryConversation.hybridRetrieval.filePath'), value: file.file_path },
    { label: t('memoryConversation.hybridRetrieval.fileType'), value: file.file_type },
  ].filter(entry => entry.value !== undefined && entry.value !== null && entry.value !== '')

  if (!entries.length) return null

  return (
    <div className="rb:mt-2 rb:rounded-lg rb:bg-gray-100 rb:p-2">
      <p className="rb:text-[10px] rb:leading-4 rb:text-gray-500">
        {t('memoryConversation.hybridRetrieval.fileTitle')}
      </p>
      {entries.map(entry => (
        <p
          className="rb:mt-0.5 rb:text-[11px] rb:leading-4 rb:text-gray-700 rb:break-all"
          key={entry.label}
        >
          <span className="rb:text-gray-500">{entry.label}: </span>
          {textValue(entry.value)}
        </p>
      ))}
    </div>
  )
}

const HybridRetrievalContent: FC<{ log: LogItem }> = ({ log }) => {
  const { t } = useTranslation()
  const data = {
    ...asRecord(log.data),
    ...asRecord(log.result),
    ...asRecord(log.input),
    ...log,
  }
  const items = Array.isArray(data.items) ? data.items.map(asRecord) : []
  const hitCount = firstValue(data, ['hit_count'])
  const memoryCount = firstValue(data, ['memory_count'])
  const shownCount = firstValue(data, ['shown_count'])

  return (
    <Flex vertical gap={10}>
      <p className="rb:text-[11px] rb:leading-4 rb:text-gray-600">
        {t('memoryConversation.hybridRetrieval.description')}
      </p>
      {(hitCount !== undefined || memoryCount !== undefined || shownCount !== undefined) && (
        <Flex gap={8} wrap>
          {hitCount !== undefined && (
            <MetricBlock
              label={t('memoryConversation.hybridRetrieval.hitCount')}
              value={textValue(hitCount)}
            />
          )}
          {memoryCount !== undefined && (
            <MetricBlock
              label={t('memoryConversation.hybridRetrieval.memoryCount')}
              value={textValue(memoryCount)}
            />
          )}
          {shownCount !== undefined && (
            <MetricBlock
              label={t('memoryConversation.hybridRetrieval.shownCount')}
              value={textValue(shownCount)}
            />
          )}
        </Flex>
      )}
      {items.length === 0 ? (
        <p className="rb:rounded-lg rb:bg-gray-100 rb:p-2.5 rb:text-[11px] rb:text-gray-500">
          {t('memoryConversation.hybridRetrieval.noItems')}
        </p>
      ) : (
        <Flex vertical gap={8}>
          {items.map((item, index) => {
            const file = asRecord(item.file)
            return (
              <div
                className="rb:rounded-lg rb:border rb:border-gray-200 rb:bg-white rb:p-2.5"
                key={String(item.id ?? item.memory_id ?? item.rank ?? index)}
              >
                <Flex align="center" gap={8} className="rb:mb-1.5!">
                  <span className="rb:inline-flex rb:size-5 rb:shrink-0 rb:items-center rb:justify-center rb:rounded-md rb:bg-primary-600 rb:text-[11px] rb:font-medium rb:text-white">
                    {textValue(item.rank ?? index + 1)}
                  </span>
                  <Tag size="small" variant="borderless" className="rb:shrink-0!">
                    {t(`memoryConversation.memoryRecall.memoryTypes.${getMemoryType(item.memory_type)}`)}
                  </Tag>
                  <span className="rb:min-w-0 rb:flex-1 rb:truncate rb:text-[11px] rb:text-gray-500">
                    {textValue(item.source, '')}
                  </span>
                  <span className="rb:shrink-0 rb:text-[11px] rb:text-blue-500">
                    {t('memoryConversation.hybridRetrieval.score')} {formatScore(item.score)}
                  </span>
                </Flex>
                <p className="rb:whitespace-pre-wrap rb:wrap-break-word rb:text-[12px] rb:leading-5 rb:text-gray-900">
                  {textValue(item.content, '')}
                </p>
                {Object.keys(file).length > 0 && <MemoryFileInfo file={file} />}
              </div>
            )
          })}
        </Flex>
      )}
    </Flex>
  )
}

export default HybridRetrievalContent
