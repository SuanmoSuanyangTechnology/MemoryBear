import { applicationPart1 } from './applicationPart1'
import { applicationPart2 } from './applicationPart2'

export const application = {
  application: {
    ...applicationPart1,
    ...applicationPart2,
    configVersionConflict: 'Another page or user has changed this configuration. Reload the latest configuration before continuing.',
    configVersionInvalid: 'Unable to verify the configuration version. Reload the latest configuration before continuing.',
    confirmConfigReload: 'Reloading will discard unsaved changes. Continue?',
    configSaving: 'Saving in progress. Please wait.',
    configChangedDuringSave: 'The configuration changed while saving. Please save again.',
  },
}
