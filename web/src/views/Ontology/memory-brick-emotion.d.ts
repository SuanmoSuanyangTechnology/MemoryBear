declare module 'memory-brick-emotion-strategy-form' {
  import type { FormInstance } from 'antd'
  import type { ComponentType } from 'react'
  import type { EmotionGroup } from './emotions'

  const EmotionStrategyForm: ComponentType<{
    form: FormInstance
    locale: unknown
    emotions: EmotionGroup[]
    emotionIds: string[]
    displayedEmotionCode?: string
    readOnly: boolean
    selectEmotion: (code: string) => void
    deselectEmotion: (code: string) => void
  }>
  export default EmotionStrategyForm
}
