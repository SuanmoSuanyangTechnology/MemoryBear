import { createContext, useContext } from 'react'
import type { ConfigVersion } from '../configVersion'

export const ConfigVersionContext = createContext<ConfigVersion | null>(null)

export function useConfigVersion() {
  const version = useContext(ConfigVersionContext)
  if (!version) throw new Error('Missing application configuration provider')
  return version
}
