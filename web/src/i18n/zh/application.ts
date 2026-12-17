import { applicationPart1 } from './applicationPart1'
import { applicationPart2 } from './applicationPart2'

export const application = {
  application: {
    ...applicationPart1,
    ...applicationPart2,
    configVersionConflict: '当前配置已被其他页面或用户修改，请重新加载最新配置后再操作',
    configVersionInvalid: '无法确认配置版本，请重新加载最新配置后再操作',
    confirmConfigReload: '重新加载会丢失当前未保存的修改，确认继续吗？',
    configSaving: '正在保存，请稍后再操作',
    configChangedDuringSave: '保存期间配置有新的修改，请再次保存',
  },
}
