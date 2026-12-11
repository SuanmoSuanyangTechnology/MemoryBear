import manage from './manage.json'
import space from './space.json'
import { isPrivateAvailable } from '@/utils/private'

/**
 * Toggle workbench menu visibility based on whether the private package is available:
 * - Private package supported (@redbear/memory-brick available) → show [Prompt Tuning]
 * - Private package unsupported → show [Prompt Engineering]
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
