/**
 * useRouteGuard Hook
 *
 * Authentication + menu-level route guarding:
 * - Validate login state (authToken cookie); redirect to /login when signed out
 * - Load the current user's effective permission snapshot (GET /menus)
 * - Validate via the route → menu permission code mapping; redirect to /no-permission when unauthorized
 * - Allow through when the permission snapshot is not ready or degraded (enforced=false), keeping the app usable while the backend is unavailable
 */

import { useEffect } from 'react';
import { useNavigate, useLocation } from 'react-router-dom';

import { cookieUtils } from '@/utils/request';
import { usePermission } from '@/hooks/usePermission';
import { useUser } from '@/store/user';
import { isPublicRoute, resolveRoutePermission, resolveRouteStorageTypes } from '@/routes/permissionMap';

export const useRouteGuard = (source?: 'space' | 'manage') => {
  const navigate = useNavigate();
  const location = useLocation();
  const { data, loading, enforced, load, hasMenu } = usePermission();
  const { storageType } = useUser();
  const storageTypes = resolveRouteStorageTypes(location.pathname);
  const requiredCode = resolveRoutePermission(location.pathname);
  const storagePending = storageTypes !== null && storageType === null;
  const storageBlocked = storageTypes !== null && storageType !== null && !storageTypes.includes(storageType);
  const permissionBlocked = enforced && Boolean(data) && Boolean(requiredCode) && !hasMenu(requiredCode || '');
  const isBlocked = storagePending || storageBlocked || permissionBlocked;

  /** Ensure the permission snapshot is loaded on mount */
  useEffect(() => {
    if (!cookieUtils.get('authToken')) return;
    load();
  }, [load]);

  /** Re-run login state and menu permission checks on route changes */
  useEffect(() => {
    if (isPublicRoute(location.pathname)) return;

    if (!cookieUtils.get('authToken')) {
      navigate('/login', { replace: true });
      return;
    }
    // Redirect graph-memory-only routes when the current space storage type is not supported
    if (storageTypes && storageType !== null && !storageTypes.includes(storageType)) {
      navigate('/no-permission-space', { replace: true });
      return;
    }
    if (loading || !data || !enforced) return;

    if (requiredCode && !hasMenu(requiredCode)) {
      navigate(source === 'space' ? '/no-permission-space' : '/no-permission', { replace: true });
    }
  }, [
    navigate,
    location.pathname,
    location.search,
    location.hash,
    data,
    loading,
    enforced,
    hasMenu,
    source,
    storageType,
    storageTypes,
    requiredCode,
  ]);

  return {
    currentPath: location.pathname,
    search: location.search,
    hash: location.hash,
    isChecking: loading || !data,
    isBlocked,
  };
};

export default useRouteGuard;
