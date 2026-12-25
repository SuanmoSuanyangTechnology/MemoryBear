import { create } from 'zustand'

import { getWorkspaceModels } from '@/api/workspaces'
import type { SpaceConfigData } from '@/views/SpaceConfig/types'

interface WorkspaceModelsState {
  /** Saved workspace model config for the current space */
  config: SpaceConfigData | null
  loading: boolean
  loaded: boolean
  /** Fetch workspace model config; deduplicates concurrent requests */
  fetch: (force?: boolean) => Promise<SpaceConfigData | null>
  clear: () => void
}

/** Incremented on clear to ignore responses from a previous space session */
let requestSeq = 0
let activePromise: Promise<SpaceConfigData | null> | null = null

/** Global space-level store for workspace model config and deprecated model reminders */
export const useWorkspaceModels = create<WorkspaceModelsState>((set, get) => ({
  config: null,
  loading: false,
  loaded: false,

  fetch: (force = false) => {
    const state = get()
    if (!force && state.loaded) {
      return Promise.resolve(state.config)
    }
    if (activePromise) {
      return activePromise
    }

    const requestId = ++requestSeq
    set({ loading: true })

    const request = getWorkspaceModels()
      .then((res) => {
        if (requestId !== requestSeq) return null
        const nextConfig = (res || null) as SpaceConfigData | null
        activePromise = null
        set({ config: nextConfig, loaded: true, loading: false })
        return nextConfig
      })
      .catch((error) => {
        if (requestId !== requestSeq) return null
        console.error('Failed to load workspace models:', error)
        activePromise = null
        set({ loading: false, loaded: true })
        return null
      })

    activePromise = request
    return request
  },

  clear: () => {
    requestSeq += 1
    activePromise = null
    set({ config: null, loading: false, loaded: false })
  },
}))
