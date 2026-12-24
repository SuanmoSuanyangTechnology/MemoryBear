/** 一级情绪编码配色（情绪时间轴/概览返回的 emotions[].type 为一级编码）。 */
export const EMOTION_COLORS: Readonly<Record<string, string>> = {
  neutral: '#98A2B1',
  positive_acknowledgment: '#4DA6A3',
  positive_affect: '#4FA274',
  conflict_repair: '#E26060',
  emotional_support: '#5989BD',
  cognitive_guidance: '#8978BD',
  casual_engagement: '#EEB342',
}

export const EMOTION_COLOR_CLASSES: Readonly<Record<string, string>> = {
  neutral: 'rb:bg-[#98A2B1]',
  positive_acknowledgment: 'rb:bg-[#4DA6A3]',
  positive_affect: 'rb:bg-[#4FA274]',
  conflict_repair: 'rb:bg-[#E26060]',
  emotional_support: 'rb:bg-[#5989BD]',
  cognitive_guidance: 'rb:bg-[#8978BD]',
  casual_engagement: 'rb:bg-[#EEB342]',
}

export const UNKNOWN_EMOTION_COLOR = '#B8BEC7'
export const UNKNOWN_EMOTION_COLOR_CLASS = 'rb:bg-[#B8BEC7]'

export const emotionColor = (type: string) =>
  EMOTION_COLORS[type.trim().toLowerCase()] ?? UNKNOWN_EMOTION_COLOR

export const emotionColorClass = (type: string) =>
  EMOTION_COLOR_CLASSES[type.trim().toLowerCase()] ?? UNKNOWN_EMOTION_COLOR_CLASS
