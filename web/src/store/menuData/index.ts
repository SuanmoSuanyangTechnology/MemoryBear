import manage from './manage.json'
import space from './space.json'
import { isPrivateAvailable } from '@/utils/private'

/**
 * Workbench menu visibility: always show [Prompt] (提示词工程), always hide [Prompt Tuning] (提示词调优).
 */
space.forEach((group) => {
  group.subs?.forEach((menu) => {
    if (!menu) return
    if (menu.code === 'prompt') {
      menu.display = !isPrivateAvailable
    } else if (menu.code === 'promptTuning') {
      menu.display = isPrivateAvailable
    }
  })
})

export default { manage, space }
