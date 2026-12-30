import { create } from 'zustand'
import { getMenus, type MenusPayload, type SidebarGroup } from '@/api/menu'
import { cookieUtils } from '@/utils/request'

interface PermissionState {
  data: MenusPayload | null
  loading: boolean
  error: string | null
  groups: SidebarGroup[]
  menuCodes: string[]
  tabKeys: string[]
  actionKeys: string[]
  /** false means auth enforcement is off (not loaded or degraded), in which case everything is allowed through; the backend remains the authoritative gate */
  enforced: boolean
  load: (force?: boolean) => Promise<void>
  clear: () => void
  hasMenu: (code: string) => boolean
  hasTab: (key: string) => boolean
  hasAction: (code: string) => boolean
}

export const usePermissionStore = create<PermissionState>((set, get) => ({
  data: null,
  loading: false,
  error: null,
  groups: [],
  menuCodes: [],
  tabKeys: [],
  actionKeys: [],
  enforced: false,

  load: async (force = false) => {
    if (get().loading) return
    if (!force && get().data) return
    if (!cookieUtils.get('authToken')) {
      get().clear()
      return
    }
    set({ loading: true, error: null })
    try {
      const data = await getMenus()
      set({
        data,
        groups: data.groups ?? [],
        menuCodes: data.permissions?.menus ?? [],
        tabKeys: data.permissions?.tabs ?? [],
        actionKeys: data.permissions?.actions ?? [],
        enforced: true,
        loading: false,
      })
    } catch (error) {
      // On permission API failure, degrade to no enforcement (allow all) to avoid locking out the app; the server still adjudicates independently
      set({
        data: null,
        groups: [],
        menuCodes: [],
        tabKeys: [],
        actionKeys: [],
        enforced: false,
        loading: false,
        error: error instanceof Error ? error.message : String(error),
      })
    }
  },

  clear: () =>
    set({
      data: null,
      groups: [],
      menuCodes: [],
      tabKeys: [],
      actionKeys: [],
      enforced: false,
      loading: false,
      error: null,
    }),

  hasMenu: (code) => !get().enforced || get().menuCodes.includes(code),
  hasTab: (key) => !get().enforced || get().tabKeys.includes(key),
  hasAction: (code) => !get().enforced || get().actionKeys.includes(code),
}))
