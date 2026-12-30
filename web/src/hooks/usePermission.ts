import { usePermissionStore } from '@/store/permission'
import { cookieUtils } from '@/utils/request'

/** Read the current user's effective permission snapshot (menus/tabs/actions) for visibility/disable logic in web components */
export const usePermission = () => {
  const data = usePermissionStore((s) => s.data)
  const loading = usePermissionStore((s) => s.loading)
  const error = usePermissionStore((s) => s.error)
  const groups = usePermissionStore((s) => s.groups)
  const menuCodes = usePermissionStore((s) => s.menuCodes)
  const tabKeys = usePermissionStore((s) => s.tabKeys)
  const actionKeys = usePermissionStore((s) => s.actionKeys)
  const enforced = usePermissionStore((s) => s.enforced)
  const load = usePermissionStore((s) => s.load)
  const hasMenu = usePermissionStore((s) => s.hasMenu)
  const hasTab = usePermissionStore((s) => s.hasTab)
  const hasAction = usePermissionStore((s) => s.hasAction)
  /** `/menus` has not returned yet (loading or not started with token); after failure degrade to render instead of blocking forever */
  const isChecking = Boolean(cookieUtils.get('authToken')) && (loading || (!data && !error))

  return {
    data,
    loading,
    error,
    isChecking,
    groups,
    menuCodes,
    tabKeys,
    actionKeys,
    enforced,
    load,
    hasMenu,
    hasTab,
    hasAction,
  }
}

export default usePermission
