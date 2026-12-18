import { request } from '@/utils/request'

export interface EmotionLabel {
  emotion_code: string
  emotion_label: string
}

export interface EmotionGroup extends EmotionLabel {
  polarity: string
  children: EmotionLabel[]
}

export interface EmotionDetail extends EmotionLabel {
  parent_emotion_code: string | null
  decision_criteria: string | null
  exclusion_boundary: string | null
  default_tone: string | null
  default_do_list: string[]
  default_avoid_list: string[]
}

export interface EmotionStrategy {
  emotion_code: string
  tone: string | null
  do_list: string[]
  avoid_list: string[]
  selected_secondary_codes?: string[]
}

export const emotionCatalogPath = '/memory/ontology/emotions'
export const getEmotionDetail = (code: string) =>
  request.get<EmotionDetail>(`${emotionCatalogPath}/${encodeURIComponent(code)}`)
