import { useState, type FC } from 'react'
import { Flex, Tooltip } from 'antd'
import { useTranslation } from 'react-i18next'

import Tag from '@/components/Tag'
import CodeBlock from '@/components/Markdown/CodeBlock'
import Empty from '@/components/Empty'
import { OLD_META_DATA_KEY_FIELDS, NEW_META_DATA_KEY_FIELDS } from '@/views/UserMemoryDetail/constant'
import type { LogItem } from '../types'

type RecordValue = Record<string, unknown>

const asRecord = (value: unknown): RecordValue => (
  value && typeof value === 'object' && !Array.isArray(value)
    ? value as RecordValue
    : {}
)

const firstText = (source: RecordValue, keys: string[]) => {
  for (const key of keys) {
    const value = source[key]
    if (typeof value === 'string' && value.trim()) return value
  }
  return undefined
}

const toTextArray = (value: unknown): string[] => {
  if (value === undefined || value === null || value === '') return []
  if (Array.isArray(value)) {
    return value
      .map(item => (typeof item === 'string' ? item.trim() : String(item)))
      .filter(Boolean)
  }
  if (typeof value === 'string') return [value.trim()].filter(Boolean)
  return [String(value)]
}

const UserMetadataContent: FC<{ log: LogItem }> = ({ log }) => {
  const { t } = useTranslation()
  const [showRaw, setShowRaw] = useState(false)
  const data = asRecord(log.data)
  const profile = asRecord(data.profile ?? data.metadata ?? data.user_metadata)
  const profileData = asRecord(profile.data)
  const source = Object.keys(profileData).length ? profileData : profile
  const aliases = toTextArray(source.aliases_name ?? source.aliases ?? source.alias)
  const name = String(aliases[0] ?? source.name ?? t('memoryConversation.userMetadata.unknownUser'))
  const nodeId = firstText(data, ['node_id', 'id']) ?? `meta_user_${name}`
  const hasOldMetaData = OLD_META_DATA_KEY_FIELDS.some(key => (
    key !== 'alias' && toTextArray(source[key]).length > 0
  ))
  const metaDataKeyFields = (hasOldMetaData ? OLD_META_DATA_KEY_FIELDS : NEW_META_DATA_KEY_FIELDS)
    .filter(key => key !== 'alias')
  const fieldGroups = metaDataKeyFields
    .map(key => ({ key, values: toTextArray(source[key]) }))
    .filter(group => group.values.length > 0)
  const description = firstText(source, ['description', 'description_summary'])
    ?? t('memoryConversation.userMetadata.profileDescription', {
      name: aliases.join(', ') || name,
      fields: fieldGroups
        .map(group => t(`userMemory.meta_data.${group.key}`, { defaultValue: group.key }))
        .join(','),
    })

  if (!data?.has_profile) {
    return <Empty size={88} subTitle={t('memoryConversation.userMetadata.noMetadataBadge')} />
  }

  return (
    <Flex vertical gap={10}>
      <Flex align="center" justify="space-between" gap={8}>
        <Flex align="center" gap={6}>
          <span className="rb:text-[12px] rb:font-medium rb:text-blue-500">
            {t('memoryConversation.userMetadata.metadataBadge')}
          </span>
          <Tag size="small" variant="borderless" color="success">
            {t('memoryConversation.userMetadata.loaded')}
          </Tag>
        </Flex>
        <span className="rb:shrink-0 rb:text-[11px] rb:text-orange-200">
          {t('memoryConversation.userMetadata.notRanked')}
        </span>
      </Flex>
      <Flex align="center" justify="space-between" gap={8}>
        <Tooltip title={nodeId}>
          <div className="rb:min-w-0 rb:flex-1 rb:overflow-hidden rb:text-ellipsis rb:whitespace-nowrap rb:text-[12px]">
            {nodeId}
          </div>
        </Tooltip>
        <span className="rb:shrink-0 rb:text-[11px] rb:text-gray-500">
          {t('memoryConversation.userMetadata.fieldsLoaded', { count: fieldGroups.length })}
        </span>
      </Flex>
      {aliases.length > 0 && (
        <div>
          <p className="rb:text-[11px] rb:text-gray-500">
            {t('memoryConversation.userMetadata.aliasesName')}
          </p>
          <Flex wrap gap={4} className="rb:mt-1!">
            {aliases.map(alias => (
              <span
                className="rb:rounded-md rb:border rb:border-gray-200 rb:bg-white rb:px-2 rb:py-0.5 rb:text-[11px] rb:text-gray-900"
                key={alias}
              >
                {alias}
              </span>
            ))}
          </Flex>
        </div>
      )}
      <p className="rb:whitespace-pre-wrap rb:wrap-break-word rb:text-[12px] rb:leading-4.5 rb:text-gray-600">
        {description}
      </p>
      {fieldGroups.length > 0 && (
        <div className="rb:flex rb:flex-col rb:gap-2">
          {fieldGroups.map(group => (
            <div
              className="rb:rounded-lg rb:border rb:border-gray-200 rb:bg-white rb:p-2"
              key={group.key}
            >
              <p className="rb:text-[11px] rb:leading-4 rb:text-gray-500">
                {t(`userMemory.meta_data.${group.key}`, { defaultValue: group.key })}
              </p>
              <Flex wrap gap={4} className="rb:mt-1!">
                {group.values.map(value => (
                  <span
                    className="rb:rounded-md rb:bg-[#ECF2FE] rb:px-2 rb:py-0.5 rb:text-[11px] rb:leading-4 rb:text-gray-900 rb:wrap-break-word"
                    key={value}
                  >
                    {value}
                  </span>
                ))}
              </Flex>
            </div>
          ))}
        </div>
      )}
      <p className="rb:border-t rb:border-dashed rb:border-gray-200 rb:pt-2 rb:text-[11px] rb:leading-4 rb:text-gray-600">
        {t('memoryConversation.userMetadata.resultDescription')}
      </p>
      <div>
        <Flex align="center" justify="space-between" gap={8}>
          <p className="rb:text-[11px] rb:text-gray-600">
            {t('memoryConversation.userMetadata.profile')}
          </p>
          <button
            type="button"
            className="rb:cursor-pointer rb:border-0 rb:bg-transparent rb:p-0 rb:text-[11px] rb:text-blue-500"
            onClick={() => setShowRaw(previous => !previous)}
          >
            {t(showRaw ? 'memoryConversation.collapseRaw' : 'memoryConversation.expandRaw')}
          </button>
        </Flex>
        {showRaw && (
          <div className="rb:mt-1 rb:rounded-lg rb:border rb:border-gray-200 rb:overflow-hidden">
            <CodeBlock
              size="small"
              background="#FFFFFF"
              needCopy
              value={JSON.stringify(profile, null, 2)}
            />
          </div>
        )}
      </div>
      <p className="rb:text-[11px] rb:leading-4 rb:text-gray-600">
        {t('memoryConversation.userMetadata.source', { id: nodeId })}
      </p>
    </Flex>
  )
}

export default UserMetadataContent
