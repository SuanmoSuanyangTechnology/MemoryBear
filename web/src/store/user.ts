/*
 * @Author: ZhaoYing 
 * @Date: 2026-02-02 16:33:54 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-02-28 17:21:20
 */
/**
 * User Store
 * 
 * Manages user authentication and profile with:
 * - User information storage
 * - Login/logout functionality
 * - Token management (access & refresh)
 * - Workspace storage type
 * - Navigation guards for workspace access
 * 
 * @store
 */

import { create } from 'zustand'
import { clearAuthData } from '@/utils/auth';
import type { User } from '@/views/UserManagement/types'
import { getUsers, refreshToken, logout } from '@/api/user'
import { getWorkspaceStorageType } from '@/api/workspaces';
import { cookieUtils } from '@/utils/request'
import { usePermissionStore } from '@/store/permission';
import { useNotification } from '@/store/notification';
import { resolveFirstAccessibleMenu } from '@/utils/firstMenu';

/** Login information interface */
export interface LoginInfo {
  access_token: string;
  expires_at: string;
  refresh_expires_at: string;
  refresh_token: string;
  token_type: 'bearer'
}

/** User state interface */
export interface UserState {
  /** Current user information */
  user: User;
  /** Login token information */
  loginInfo: LoginInfo;
  /** Workspace storage type */
  storageType: string | null;
  /** Update login information */
  updateLoginInfo: (values: LoginInfo) => void;
  /** Get user information */
  getUserInfo: (flag?: boolean, notNeedJump?: boolean) => void;
  /** Clear user information */
  clearUserInfo: () => void;
  /** Logout user */
  logout: () => void;
  /** Get workspace storage type */
  getStorageType: () => void;
  /** Check and redirect if workspace not set */
  checkJump: () => void;
}

/** Pages that don't require workspace */
export const whitePage = [
  '/conversation',
  '/login',
  '/invite-register',
  'jump'
]

/** User store */
export const useUser = create<UserState>((set, get) => ({
  user: localStorage.getItem('user') ? JSON.parse(localStorage.getItem('user') || '{}') as User : {} as User,
  loginInfo: {} as LoginInfo,
  storageType: null,
  updateLoginInfo: (values: LoginInfo) => {
    cookieUtils.set('authToken', values.access_token);
    cookieUtils.set('refreshToken', values.refresh_token);
    set({ loginInfo: values });
  },
  getUserInfo: async (flag?: boolean, notNeedJump?: boolean) => {
    if (!cookieUtils.get('authToken')) {
      return
    }
    const { checkJump } = get()
    try {
      /** Always refresh user info from the server so workspace data stays in sync across windows on page reload */
      const res = await getUsers()
      const response = res as User;
      set({ user: response })
      localStorage.setItem('user', JSON.stringify(response))
      if (flag) {
        /** Inside a space use the space menu, outside use the manage menu; navigate to the first permitted menu */
        const isInside = !!(response.role && response.current_workspace_id);
        const source = isInside ? 'space' : 'manage';
        const fallback = isInside ? '/' : '/index';
        let target = fallback;
        try {
          await usePermissionStore.getState().load(true);
          const { hasMenu } = usePermissionStore.getState();
          const firstAccessible = resolveFirstAccessibleMenu(source, hasMenu);
          if (firstAccessible) {
            target = firstAccessible;
          } else if (isInside) {
            // 空间层没有任何有权限的菜单：提示无权限
            target = '/no-permission-space';
          }
        } catch (error) {
          console.error('Failed to resolve first accessible menu:', error);
        }
        window.location.href = `/#${target.startsWith('/') ? target : `/${target}`}`;
        return
      }
      if (!notNeedJump) {
        checkJump()
      }
    } catch (err) {
      console.error('Failed to fetch user info:', err);
      /** Fall back to cached user info if the refresh request fails */
      if (!flag && !notNeedJump) {
        checkJump()
      }
    }
  },
  clearUserInfo: () => {
    set({ user: {} as User })
    useNotification.getState().reset();
    clearAuthData();
  },
  logout: () => {
    logout()
      .then(() => {
        const { clearUserInfo } = get()
        clearUserInfo()
        window.location.href = '/#/login'
      })
      .catch((err) => {
        console.error('Failed to logout:', err)
      })
  },
  refreshToken: () => {
    refreshToken()
      .then((res) => {
        const response = res as { refresh_token: string }
        cookieUtils.set('authToken', response.refresh_token);
      })
      .catch((err) => {
        console.error('Failed to refresh token:', err)
      })
  },
  getStorageType: () => {
    getWorkspaceStorageType()
      .then((res) => {
        const response = res as { storage_type: string };
        set({ storageType: response.storage_type || 'neo4j' });
      })
      .catch(() => {
        console.error('Failed to load storage type');
      })
  },
  checkJump: () => {
    const localUser = JSON.parse(localStorage.getItem('user') || '{}') as User;
    const hash = window.location.hash;

    /** Redirect to index if user has no workspace and not on whitelist page */
    if (localUser.id && (!localUser.current_workspace_id || localUser.current_workspace_id === '') && !whitePage.find(vo => hash.includes(vo))) {
      console.log('whitePage', whitePage.find(vo => hash.includes(vo)))
      window.location.href = '/#/index'
    }
  },
}))
