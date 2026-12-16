import manage from './manage.json'
import space from './space.json'

/**
 * Workbench menu visibility: always show [Prompt] (提示词工程), always hide [Prompt Tuning] (提示词调优).
 */
space.forEach((group) => {
  group.subs?.forEach((menu) => {
    if (!menu) return
    if (menu.code === 'prompt') {
      menu.display = true
    } else if (menu.code === 'promptTuning') {
      menu.display = false
    }
  })
})

export default { manage, space }
