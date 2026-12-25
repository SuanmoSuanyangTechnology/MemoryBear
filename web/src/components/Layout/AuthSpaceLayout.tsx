/*
 * @Author: ZhaoYing 
 * @Date: 2026-02-02 15:11:43 
 * @Last Modified by:   ZhaoYing 
 * @Last Modified time: 2026-07-14 16:13:15 
 */
/**
 * AuthSpaceLayout Component
 * 
 * The authenticated layout wrapper for knowledge base (space) pages that provides:
 * - Route authentication and permission checks for space context
 * - Automatic breadcrumb navigation updates
 * - Sidebar navigation and header configured for space mode
 * - Token-based authentication validation
 * - Storage type initialization
 * 
 * @component
 */

import { Outlet } from 'react-router-dom';
import { useEffect, type FC } from 'react';
import { Layout, Flex, Spin } from 'antd';

import useRouteGuard from '@/hooks/useRouteGuard';
import { useNavigationBreadcrumbs } from '@/hooks/useNavigationBreadcrumbs';
import AppHeader from '@/components/Header';
import Sider from '@/components/SiderMenu';
import ErrorBoundary from '@/components/ErrorBoundary'
import { useUser } from '@/store/user';
import { useWorkspaceModels } from '@/store/workspaceModels';
import { cookieUtils } from '@/utils/request';
import Banners from './Banner';
import DeprecatedModelsNotice from './DeprecatedModelsNotice';


const { Content } = Layout;

/**
 * Authentication layout component for knowledge base (space) pages.
 * Similar to AuthLayout but configured for space context with storage type management.
 */
const AuthSpaceLayout: FC = () => {
  const { getUserInfo, getStorageType } = useUser();
  const fetchWorkspaceModels = useWorkspaceModels((state) => state.fetch);
  const clearWorkspaceModels = useWorkspaceModels((state) => state.clear);

  // Use route guard hook to handle authentication, permission and storage type checks for space context
  const { isBlocked } = useRouteGuard('space');
  
  // Automatically update breadcrumb navigation based on current route in space context
  useNavigationBreadcrumbs('space');
  
  // Check authentication token, fetch user info and storage type on mount
  useEffect(() => {
    const authToken = cookieUtils.get('authToken')
    if (!authToken && !window.location.hash.includes('#/login')) {
      window.location.href = `/#/login`;
    } else {
      getUserInfo()
      getStorageType() // Fetch storage type for knowledge base operations
    }
  }, []);

  // Space-level global call: load workspace models to detect deprecated models
  useEffect(() => {
    if (!cookieUtils.get('authToken')) return;
    fetchWorkspaceModels();
  }, [fetchWorkspaceModels]);

  // Reset cached config when leaving the space layout so re-entering refetches
  useEffect(() => {
    return () => {
      clearWorkspaceModels();
    };
  }, [clearWorkspaceModels]);

  return (
    <Layout className="rb:min-h-screen!">
      {/* Sidebar navigation configured for space mode */}
      <Sider source="space" />
      <Layout className="rb:max-h-screen! rb:w-screen! rb:overflow-y-auto!">
        {/* Header with breadcrumbs and user menu configured for space mode */}
        <AppHeader source="space" />
        {/* Main content area for knowledge base pages - renders child routes */}
        <Content className="rb:px-3! rb:pb-3! rb:z-0! rb:flex-1! rb:overflow-y-auto!">
          <Flex vertical gap={0} className="rb:h-full!">
            <Banners />
            <DeprecatedModelsNotice />
            <div className="rb:flex-1 rb:min-h-0! rb:overflow-hidden!">
              {/* Keep sidebar/header visible when a lazy route chunk fails to load */}
              <ErrorBoundary>
                {isBlocked ? null : <Outlet />}
              </ErrorBoundary>
            </div>
          </Flex>
        </Content>
      </Layout>
    </Layout>
  )
};

export default AuthSpaceLayout;