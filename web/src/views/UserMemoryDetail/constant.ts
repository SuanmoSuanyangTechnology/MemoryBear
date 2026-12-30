import type { EndUser } from './types'
import type { TagProps } from '@/components/Tag'

/** Maps episodic type keys to the custom Tag color presets. */
export const TAG_COLORS: Record<string, TagProps['color']> = {
  conversation: "processing",
  dialogue: 'processing',
  project_work: "success",
  learning: "warning",
  decision: "warning",
  important_event: "error",
  default: 'default'
}

export const SIDEBAR_MENU_ITEMS = [
  {
    key: 'userProfile',
    labelKey: 'userMemory.userProfile',
    iconClassName: "rb:bg-[url('@/assets/images/userMemory/userProfile.svg')]",
    activeIconClassName: "rb:bg-[url('@/assets/images/userMemory/userProfile_active.svg')]",
  },
  {
    key: 'aboutMe',
    labelKey: 'userMemory.aboutMe',
    iconClassName: "rb:bg-[url('@/assets/images/userMemory/aboutMe.svg')]",
    activeIconClassName: "rb:bg-[url('@/assets/images/userMemory/aboutMe_active.svg')]",
  },
  {
    key: 'interestDistribution',
    labelKey: 'userMemory.interestDistribution',
    iconClassName: "rb:bg-[url('@/assets/images/userMemory/interestDistribution.svg')]",
    activeIconClassName: "rb:bg-[url('@/assets/images/userMemory/interestDistribution_active.svg')]",
  },
  {
    key: 'memoryInsight',
    labelKey: 'userMemory.memoryInsight',
    iconClassName: "rb:bg-[url('@/assets/images/userMemory/memoryInsight.svg')]",
    activeIconClassName: "rb:bg-[url('@/assets/images/userMemory/memoryInsight_active.svg')]",
  },
]

type ProfileMetaDataKey = Exclude<keyof EndUser['meta_data'], 'domain_specific_info'>
export const OLD_META_DATA_KEY_FIELDS: ProfileMetaDataKey[] = ['alias', 'relations', 'goals', 'core_facts', 'interests', 'traits', 'beliefs_or_stances', 'anchors']
export const NEW_META_DATA_KEY_FIELDS: ProfileMetaDataKey[] = ['name', 'age', 'from', 'residence', 'education', 'occupation', 'family', 'religion_or_politics', 'health', 'person', 'group', 'object', 'pet']


/** 叶子级情绪编码配色（词云、显性记忆详情等处使用叶子编码）。 */
const EmotionColor: Record<string, string> = {
  neutral: '#4DA8FF',
  approval: '#4FA274',
  gratitude: '#36B5A0',
  relief: '#36B5A0',
  realization: '#65A30D',
  affection: '#F472B6',
  dependency: '#60A5FA',
  hope: '#65A30D',
  joy: '#FF8A4C',
  pride: '#EAB308',
  touched: '#F59E0B',
  playfulness: '#22C55E',
  caring: '#14B8A6',
  anger: '#FF5D34',
  frustration: '#C75B7A',
  impatience: '#F97316',
  disappointment: '#94A3B8',
  guardedness: '#64748B',
  disapproval: '#DC2626',
  disgust: '#A16207',
  sadness: '#155EEF',
  loneliness: '#667085',
  anxiety: '#D99026',
  guilt: '#7C3AED',
  embarrassment: '#D946EF',
  confusion: '#8B6BB1',
  skepticism: '#0891B2',
  curiosity: '#0EA5E9',
  gaming: '#8B5CF6',
  boredom: '#6B7280',
}
export const getEmotionColor = (emotionType: string) => {
  return EmotionColor[emotionType.trim().toLowerCase()] || '#8c8c8c'
}