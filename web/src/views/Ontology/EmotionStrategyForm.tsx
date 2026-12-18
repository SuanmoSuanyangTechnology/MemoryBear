import { useState } from 'react'
import { Button, Checkbox, Flex, Form, Typography } from 'antd'
import type { FormInstance } from 'antd'
import { useTranslation } from 'react-i18next'
import BaseEmotionStrategyForm from 'memory-brick-emotion-strategy-form'
import EmotionCategoryDetail from './EmotionCategoryDetail'
import type { EmotionGroup, EmotionLabel, EmotionStrategy } from './emotions'

interface Props {
  form: FormInstance
  locale: unknown
  emotions: EmotionGroup[]
  emotionIds: string[]
  displayedEmotionCode?: string
  readOnly: boolean
  selectEmotion: (code: string) => void
  deselectEmotion: (code: string) => void
}

export default function EmotionStrategyForm(props: Props) {
  const { form, emotions, displayedEmotionCode, readOnly } = props
  const { i18n } = useTranslation()
  const en = i18n.resolvedLanguage?.startsWith('en')
  const [detail, setDetail] = useState<EmotionLabel>()
  const strategies = Form.useWatch('emotion_strategies', { form, preserve: true }) as EmotionStrategy[] | undefined
  const parent = emotions.find((item) => item.emotion_code === displayedEmotionCode)
  const index = strategies?.findIndex((item) => item.emotion_code === displayedEmotionCode) ?? -1
  const strategy = strategies?.[index]

  return (
    <Flex vertical gap={12} className="min-h-0 flex-1 overflow-auto">
      <BaseEmotionStrategyForm {...props} />
      {!!parent?.children.length && strategy && (
        <section aria-label={en ? 'Secondary emotions' : '二级情绪'}>
          <Typography.Text strong>{en ? 'Secondary emotions' : '二级情绪'}</Typography.Text>
          <Form.Item
            name={['emotion_strategies', index, 'selected_secondary_codes']}
            className="mb-0!"
          >
            <SecondarySelection childrenLabels={parent.children} disabled={readOnly} onDetail={setDetail} />
          </Form.Item>
        </section>
      )}
      <EmotionCategoryDetail
        emotion={detail}
        strategy={strategy}
        onClose={() => setDetail(undefined)}
        onViewStrategy={(code) => setDetail(emotions.find((item) => item.emotion_code === code))}
      />
    </Flex>
  )
}

interface SelectionProps {
  childrenLabels: EmotionLabel[]
  disabled: boolean
  onDetail: (emotion: EmotionLabel) => void
  value?: string[]
  onChange?: (codes: string[]) => void
}

function SecondarySelection({ childrenLabels, disabled, onDetail, value, onChange }: SelectionProps) {
  return (
    <Checkbox.Group
      value={value ?? childrenLabels.map((item) => item.emotion_code)}
      onChange={onChange}
      disabled={disabled}
    >
      <Flex wrap gap={8}>
        {childrenLabels.map((item) => (
          <Flex key={item.emotion_code} align="center">
            <Checkbox aria-label={item.emotion_label} value={item.emotion_code} />
            <Button type="link" onClick={() => onDetail(item)}>{item.emotion_label}</Button>
          </Flex>
        ))}
      </Flex>
    </Checkbox.Group>
  )
}
