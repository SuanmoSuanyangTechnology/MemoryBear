import { useEffect, useState } from 'react'
import { Alert, Button, Collapse, Flex, Input, Spin } from 'antd'
import { useTranslation } from 'react-i18next'
import type { request as appRequest } from '@/utils/request'
import EmotionCategoryDetail from './EmotionCategoryDetail'
import { emotionCatalogPath, type EmotionGroup, type EmotionLabel } from './emotions'

export default function EmotionCatalog({ request }: { request: typeof appRequest }) {
  const { i18n } = useTranslation()
  const en = i18n.resolvedLanguage?.startsWith('en')
  const [groups, setGroups] = useState<EmotionGroup[]>()
  const [keyword, setKeyword] = useState('')
  const [selected, setSelected] = useState<EmotionLabel>()
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    let current = true
    request.get<{ items: EmotionGroup[] }>(emotionCatalogPath).then(
      ({ items }) => { if (current) setGroups(items) },
      () => { if (current) setFailed(true) },
    )
    return () => { current = false }
  }, [request])

  if (failed) return <Alert type="error" message={en ? 'Unable to load emotions' : '无法加载情绪分类'} />
  if (!groups) return <Spin />

  const query = keyword.trim().toLowerCase()
  const matches = (item: EmotionLabel) =>
    item.emotion_label.toLowerCase().includes(query) || item.emotion_code.includes(query)
  const visible = groups.filter((group) => matches(group) || group.children.some(matches))

  return (
    <Flex vertical gap={12} className="overflow-auto">
      <Input.Search allowClear placeholder={en ? 'Search emotions' : '搜索情绪分类'} onChange={(event) => setKeyword(event.target.value)} />
      <Collapse items={visible.map((group) => ({
        key: group.emotion_code,
        label: group.emotion_label,
        collapsible: group.children.length ? undefined : 'disabled',
        extra: (
          <Button type="link" onClick={(event) => { event.stopPropagation(); setSelected(group) }}>
            {en ? 'View strategy' : '查看策略'}
          </Button>
        ),
        children: (
          <Flex gap={8} wrap>
            {(matches(group) ? group.children : group.children.filter(matches)).map((child) => (
              <Button key={child.emotion_code} onClick={() => setSelected(child)}>{child.emotion_label}</Button>
            ))}
          </Flex>
        ),
      }))} />
      <EmotionCategoryDetail emotion={selected} onClose={() => setSelected(undefined)} onViewStrategy={(code) => setSelected(groups.find((group) => group.emotion_code === code))} />
    </Flex>
  )
}
