import { request } from '@/utils/request'

export interface MenuTab {
  code: string
  name: string
  name_en?: string | null
}

export interface SidebarMenu {
  code: string
  name: string
  name_en?: string | null
  space_level?: 'inside' | 'outside' | null
  path?: string | null
  icon?: string | null
  active_icon?: string | null
  sort?: number
  tabs?: MenuTab[]
  actions?: string[]
}

export interface SidebarGroup {
  name: string
  name_en?: string | null
  space_level?: 'inside' | 'outside' | null
  sort?: number
  menus: SidebarMenu[]
}

export interface MenusPayload {
  role?: string | null
  groups: SidebarGroup[]
  permissions: {
    menus: string[]
    tabs: string[]
    actions: string[]
  }
}

/** Sole tenant-side permission endpoint: sidebar + effective permission sets */
export const getMenus = (): Promise<MenusPayload> => request.get('/menus')
