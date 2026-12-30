/**
 * AppHeader Component
 * 
 * The main application header that displays breadcrumb navigation and user menu.
 * Supports different breadcrumb sources based on the current route.
 * 
 * @component
 */

import { type FC, useEffect, useMemo, useRef, useState } from 'react';
import { Layout, Dropdown, Breadcrumb, Flex, Tooltip, Button } from 'antd';
import type { MenuProps, BreadcrumbProps } from 'antd';
import { useTranslation } from 'react-i18next';
import { useLocation, useSearchParams } from 'react-router-dom';
import clsx from 'clsx';

import { useUser } from '@/store/user';
import { useMenu, type MenuItem } from '@/store/menu';
import { resolveRoutePermission } from '@/routes/permissionMap';
import styles from './index.module.css'
import SettingModal, { type SettingModalRef } from './SettingModal'
import UserInfoModal, { type UserInfoModalRef } from './UserInfoModal'
import { openHelpCenter } from '@/utils/help';
import NotificationBell from '@/components/NotificationCenter';
import PrivateWrap from '../PrivateWrap';
import { usePermission } from '@/hooks/usePermission';
import { buildMenuNameMap, pickLocalizedMenuName } from '@/utils/menuName';

const { Header } = Layout;

const resourceTabs = [
  { value: 'apps', iconClass: 'rb:bg-[url("@/assets/images/menuNew/application_gray.svg")]', activeIconClass: 'rb:bg-[url("@/assets/images/menuNew/application.svg")]' },
  { value: 'skills', iconClass: 'rb:bg-[url("@/assets/images/menuNew/skills_gray.svg")]', activeIconClass: 'rb:bg-[url("@/assets/images/menuNew/skills.svg")]' },
  { value: 'tools', iconClass: 'rb:bg-[url("@/assets/images/menuNew/tool_gray.svg")]', activeIconClass: 'rb:bg-[url("@/assets/images/menuNew/tool.svg")]' },
  { value: 'ontologies', iconClass: 'rb:bg-[url("@/assets/images/menuNew/ontology_gray.svg")]', activeIconClass: 'rb:bg-[url("@/assets/images/menuNew/ontology.svg")]' },
] as const;

/** Resource center tab value → tab permission code */
const resourceTabPermissionCode: Record<string, string> = {
  apps: 'business.resources:app',
  skills: 'business.resources:skill',
  tools: 'business.resources:tool',
  ontologies: 'business.resources:ontology',
};

/**
 * @param source - Breadcrumb source type ('space' or 'manage'), defaults to 'manage'
 */
const AppHeader: FC<{ source?: 'space' | 'manage'; }> = ({ source = 'manage' }) => {
  const { t, i18n } = useTranslation();
  const location = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();
  const settingModalRef = useRef<SettingModalRef>(null)
  const userInfoModalRef = useRef<UserInfoModalRef>(null)

  const { user, logout, storageType } = useUser();
  const { allBreadcrumbs } = useMenu();
  const { hasMenu, hasTab, groups } = usePermission();

  /**
   * Dynamically select breadcrumb source based on current route
   * - Knowledge base list: uses 'space' breadcrumb
   * - Knowledge base detail: uses 'space-detail' breadcrumb
   * - Other pages: uses the passed source prop
   */
  const getBreadcrumbSource = () => {
    const pathname = location.pathname;

    // Knowledge base list page uses default space breadcrumb
    if (pathname === '/knowledge-base') {
      return 'space';
    }

    // Knowledge base detail pages use independent breadcrumb
    if (pathname.includes('/knowledge-base/') && pathname !== '/knowledge-base') {
      return 'space-detail';
    }

    // Ontology details share the list route and provide their own breadcrumbs.
    if (pathname === '/ontology' && allBreadcrumbs['ontology-detail']?.length) {
      return 'ontology-detail';
    }

    // Other pages use the passed source
    return source;
  };

  const breadcrumbSource = getBreadcrumbSource();
  const breadcrumbs = allBreadcrumbs[breadcrumbSource] || [];

  /** /menus 返回的叶子菜单名称映射：path -> { name, name_en }，面包屑名称以接口为准 */
  const menuNameMap = useMemo(() => buildMenuNameMap(groups), [groups]);

  /** 面包屑菜单名：优先取 /menus 接口的 name/name_en，缺失时回退本地 i18n */
  const resolveBreadcrumbName = (menu: MenuItem): string => {
    const remote = pickLocalizedMenuName(menuNameMap, menu.path, i18n.language);
    if (remote) return remote;
    return menu.i18nKey ? t(menu.i18nKey) : menu.label;
  };

  const isResourceCenter = source === 'manage' && location.pathname === '/resources';
  const resourceType = searchParams.get('type') || 'apps';

  /** Resource center tabs the user has permission for */
  const availableResourceTabs = resourceTabs.filter((tab) => hasTab(resourceTabPermissionCode[tab.value]));
  const availableResourceTabKeys = availableResourceTabs.map((tab) => tab.value).join(',');

  /** When the selected tab lacks permission, switch to the first permitted tab */
  useEffect(() => {
    if (!isResourceCenter || availableResourceTabs.length === 0) return;
    const normalized = resourceType === 'mcp' ? 'tools' : resourceType;
    if (!availableResourceTabs.some((tab) => tab.value === normalized)) {
      const next = new URLSearchParams(searchParams);
      next.set('type', availableResourceTabs[0].value);
      setSearchParams(next);
    }
  }, [isResourceCenter, availableResourceTabKeys, resourceType]);

  useEffect(() => {
    if (isResourceCenter && resourceType) {
      document.title = `${t(`menu.${resourceType}`)} - ${t('memoryBear') }`
    }
  }, [resourceType, isResourceCenter, t])


  /** Handle user logout */
  const handleLogout = () => {
    logout()
  };
  const gotoHelpCenter = () => {
    const currentLang = i18n.language;
    const lang = currentLang === 'zh' ? 'zh' : 'en';
    openHelpCenter(lang);
  };

  /** User dropdown menu configuration with profile, settings, and logout options */
  const userMenuItems: MenuProps['items'] = [
    {
      key: '1',
      icon: user.username
        ? <Flex align="center" justify="center" className="rb:size-10 rb:rounded-xl rb:bg-blue-500 rb:text-white">
          {/[\u4e00-\u9fa5]/.test(user.username) ? user.username.slice(-2) : user.username[0]}
        </Flex>
        : null,
      label: (<>
        <div className="rb:text-gray-800 rb:leading-5 rb:max-w-50 rb:truncate">{user.username}</div>
        <div className="rb:text-[12px] rb:text-[#7B8085] rb:leading-4.5 rb:mt-0.5 rb:mr-2 rb:max-w-50 rb:truncate">{user.email}</div>
      </>),
    },
    {
      key: '2',
      type: 'divider',
      className: 'rb:bg-[#EBEBEB]!'
    },
    {
      key: '3',
      icon: <div className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/menuNew/userInfo.svg')]"></div>,
      label: <Flex justify="space-between" align="center">
        {t('header.userInfo')}
        <div className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/menuNew/arrow_t_r.svg')]"></div>
      </Flex>,
      className: 'rb:text-gray-800!',
      onClick: () => {
        userInfoModalRef.current?.handleOpen()
      },
    },
    {
      key: '4',
      icon: <div className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/menuNew/settings.svg')]"></div>,
      label: <Flex justify="space-between" align="center">
        {t('header.settings')}
        <div className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/menuNew/arrow_t_r.svg')]"></div>
      </Flex>,
      className: 'rb:text-gray-800!',
      onClick: () => {
        settingModalRef.current?.handleOpen()
      },
    },
    {
      key: '5',
      type: 'divider',
      className: 'rb:bg-[#EBEBEB]!'
    },
    {
      key: '6',
      icon: <div className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/menuNew/logout_red.svg')]"></div>,
      label: t('header.logout'),
      danger: true,
      className: 'rb:hover:rb:bg-transparent rb:hover:text-[#FF5D34]!',
      onClick: handleLogout,
    },
  ];

  /**
   * Format breadcrumb items with proper titles, paths, and click handlers
   * - Translates i18n keys to display text
   * - Handles custom onClick events
   * - Disables navigation for the last breadcrumb item
   */
  /** Graph-memory-only routes hidden outside Neo4j spaces */
  const GRAPH_MEMORY_PATHS = [
    '/memory',
    '/memory-engine',
    '/memory-extraction-engine',
    '/forgetting-engine',
    '/emotion-engine',
    '/reflection-engine',
    '/brain-memory',
  ];
  const isGraphMemoryPath = (path: string | null) => Boolean(
    path && GRAPH_MEMORY_PATHS.some(prefix => path === prefix || path.startsWith(`${prefix}/`)),
  );

  const formatBreadcrumbNames = () => {
    const filtered = breadcrumbs.filter((item) => {
      if (item.type === 'group') return false;
      const code = item.path ? resolveRoutePermission(item.path) : null;
      if (code && !hasMenu(code)) return false;
      if (isGraphMemoryPath(item.path) && storageType !== 'neo4j') return false;
      return true;
    });
    return filtered.map((menu, index) => {
      const label = resolveBreadcrumbName(menu);
      const isLast = index === filtered.length - 1;
      const item: any = {
        title: (
          <Tooltip title={label} placement="bottom">
            <span className={styles.breadcrumbTitle}>{label}</span>
          </Tooltip>
        ),
      };

      if (!isLast) {
        if ((menu as any).onClick) {
          item.onClick = (e: React.MouseEvent) => {
            e.preventDefault();
            (menu as any).onClick(e);
          };
          item.href = '#';
        } else if (menu.path && menu.path !== '#') {
          item.path = menu.path;
        }
      }

      return item;
    });
  }

  const [open, setOpen] = useState(false);
  const handleOpenChange = (open: boolean) => {
    setOpen(open);
  }

  return (
    <Header className={styles.header}>
      {isResourceCenter ? (
        <Flex align="center" gap={8} className="rb:flex-1! rb:min-w-0!">
          {availableResourceTabs.length
            ? availableResourceTabs.map(tab => {
              const isActive = tab.value === (resourceType === 'mcp' ? 'tools' : resourceType || 'apps')
              return (
                <Flex
                  key={tab.value}
                  align="center" justify="center" gap={4}
                  className={clsx('rb:h-9 rb:min-w-19.5 rb:px-3! rb:rounded-xl rb:text-gray-600 rb:cursor-pointer rb:whitespace-nowrap rb:hover:bg-gray-400 rb:hover:text-gray-800', {
                    'rb:bg-gray-400 rb:text-gray-800 rb:font-medium': isActive,
                  })}
                  onClick={() => {
                    const next = new URLSearchParams(searchParams);
                    next.set('type', tab.value);
                    setSearchParams(next);
                  }}
                >
                  <div className={clsx("rb:size-4.5 rb:bg-cover", isActive ? tab.activeIconClass : tab.iconClass)} />
                  {t(`menu.${tab.value}`)}
                </Flex>
              )
            })
            : <div></div>
          }
        </Flex>
      ) : <Breadcrumb separator="<" items={formatBreadcrumbNames() as BreadcrumbProps['items']} className="rb:font-medium! rb:flex-1!" />}

      <Flex gap={12} align="center" className="rb:shrink-0! rb:ml-auto">
        <PrivateWrap>
          {() => <NotificationBell />}
        </PrivateWrap>
        <Button
          icon={<div className="rb:size-3.5 rb:bg-cover rb:bg-[url('@/assets/images/common/question.svg')]"></div>}
          className="rb:px-2! rb:rounded-[10px]!"
          onClick={gotoHelpCenter}
        >
          {t('quickActions.helpCenter')}
        </Button>
        {/* User info dropdown menu */}
        {user.username && (
          <Dropdown
            menu={{
              items: userMenuItems
            }}
            onOpenChange={handleOpenChange}
            overlayClassName={styles.userDropdown}
          >
            <Flex align="center" className="rb:cursor-pointer rb:font-medium">
              {user.username && <Flex align="center" justify="center" className="rb:size-8 rb:rounded-xl rb:bg-blue-500 rb:text-white rb:mr-2!">
                {/[\u4e00-\u9fa5]/.test(user.username) ? user.username.slice(-2) : user.username[0]}
              </Flex>}
              <span className="rb:text-gray-800 rb:text-[12px] rb:leading-4 rb:mr-1 rb:max-w-30 rb:truncate">{user.username}</span>
              <div className={clsx("rb:size-3 rb:bg-cover rb:bg-[url('@/assets/images/common/arrow_up.svg')]", {
                'rb:rotate-180': !open,
              })}></div>
            </Flex>
          </Dropdown>
        )}
      </Flex>
      <SettingModal
        ref={settingModalRef}
      />
      <UserInfoModal
        ref={userInfoModalRef}
      />
    </Header>
  );
};

export default AppHeader;