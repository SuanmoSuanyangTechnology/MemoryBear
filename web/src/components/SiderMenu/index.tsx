/**
 * SiderMenu Component
 * 
 * A collapsible sidebar navigation menu with:
 * - Dynamic menu generation from configuration
 * - Active state management with icon switching
 * - Nested submenu support
 * - Workspace/space context switching
 * - Role-based menu filtering
 * - Internationalization support
 * 
 * @component
 */
import type { MenuProps } from 'antd';
import { Menu as AntMenu, Divider, Flex, Layout } from 'antd';
import clsx from 'clsx';
import { useCallback, useEffect, useMemo, useRef, useState, type FC } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate } from 'react-router-dom';

import { useSubscription } from '@/store/subscription';
import logo from '@/assets/images/logo.png';
import { useMenu, type MenuItem } from '@/store/menu';
import { usePermission } from '@/hooks/usePermission';
import { resolveRoutePermission } from '@/routes/permissionMap';
import { useUser } from '@/store/user';
import { isPrivateAvailable } from '@/utils/private';
import { buildMenuNameMap, buildGroupNameList, pickLocalizedMenuName } from '@/utils/menuName';
import styles from './index.module.css';
import SubscriptionDetailModal, { type SubscriptionDetailModalRef } from './SubscriptionDetailModal';
import SwitchSpaceModal, { type SwitchSpaceModalRef } from './SwitchSpaceModal';
import { formatDateTime } from '@/utils/format'

export interface PackagePlan {
  id: string
  name: string
  name_en?: string
  version: string
  category: string
  tier_level: number
  price: number
  billing_cycle: string
  core_value?: string
  core_value_en?: string
  tech_support?: string
  tech_support_en?: string
  sla_compliance?: string
  sla_compliance_en?: string
  page_customization?: string
  page_customization_en?: string
  theme_color?: string
}

export interface SubscriptionQuota {
  app_quota: number
  model_quota: number
  skill_quota: number
  end_user_quota: number
  workspace_quota: number
  api_ops_rate_limit: number
  memory_engine_quota: number
  ontology_project_quota: number
  knowledge_capacity_quota: number
}

export interface Subscription {
  subscription_id: string | null
  tenant_id: string
  package_plan_id: string
  package_version: string
  package_plan: PackagePlan
  started_at: number | null
  expired_at: number | null
  status: string
  quotas: SubscriptionQuota
  created_at: number
  updated_at: number
}

const { Sider } = Layout;

/** Sidebar menu component with collapsible navigation */
const Menu: FC<{
  /** Menu display mode */
  mode?: 'vertical' | 'horizontal' | 'inline';
  /** Menu context (space or manage) */
  source?: 'space' | 'manage';
}> = ({ mode = 'inline', source = 'manage' }) => {
  const navigate = useNavigate();
  const location = useLocation();
  const { t, i18n } = useTranslation();
  const [selectedKeys, setSelectedKeys] = useState<string[]>([]);
  const { allMenus, collapsed, loadMenus, toggleSider } = useMenu()
  const { hasMenu, groups, menuCodes, enforced } = usePermission()
  const [menus, setMenus] = useState<MenuItem[]>([])
  const { user, storageType } = useUser()
  const subscriptionDetailRef = useRef<SubscriptionDetailModalRef>(null)
  const switchSpaceModalRef = useRef<SwitchSpaceModalRef>(null)

  /** 结合 user.permissions 与套餐/私有包计算无权限的菜单 code 列表（与 /menus 权限叠加判断） */
  const noAuthList = useMemo(() => {
    const permissions = Array.isArray(user?.permissions) ? user.permissions : [];
    const hasAll = permissions.includes('all');
    const hasPricing = hasAll || permissions.includes('pricing');
    console.log('hasPricing', hasPricing)
    const list: string[] = [];
    // user 菜单：无 user / all 权限时隐藏
    if (!hasAll && !permissions.includes('user')) list.push('user');
    if (!hasPricing) {
      list.push('pricing', 'account');
    } else if (!isPrivateAvailable && !list.includes('account')) {
      list.push('account');
    }
    if (!isPrivateAvailable) {
      list.push('brainMemory', 'ontology', 'communityMarket');
    }
    if (storageType !== 'neo4j') {
      list.push('brainMemory', 'memory');
    }
    if (storageType !== 'neo4j') {
      list.push('ontology');
    }
    return list;
  }, [user, storageType]);

  /** /menus 返回的叶子菜单名称映射：path -> { name, name_en }，菜单显示名称以接口为准 */
  const menuNameMap = useMemo(() => buildMenuNameMap(groups), [groups]);

  /** /menus 返回的分组名称（按 space_level 过滤 + sort 排序，与本地菜单分组顺序一致） */
  const groupNameList = useMemo(() => buildGroupNameList(groups, source), [groups, source]);

  /** 菜单显示名称：优先取 /menus 接口的 name/name_en，缺失时回退本地 i18n */
  const pickMenuName = useCallback((menu: MenuItem): string => {
    if (menu.type !== 'group') {
      const remote = pickLocalizedMenuName(menuNameMap, menu.path, i18n.language);
      if (remote) return remote;
    }
    return menu.i18nKey ? t(menu.i18nKey) : menu.label;
  }, [menuNameMap, i18n.language, t]);

  /** Filter by menu permission: leaf menus resolve a menu code from path and hide when unauthorized; groups (type=group) skip permission checks and are hidden only when they have no visible children */
  const filterByMenuPermission = useCallback((list: MenuItem[]): MenuItem[] => {
    return list
      .map((menu) => {
        const isGroup = menu.type === 'group';
        const requiredCode = !isGroup && menu.path ? resolveRoutePermission(menu.path) : null;
        if (requiredCode && !hasMenu(requiredCode)) return null;
        if (menu.code && noAuthList.includes(menu.code)) return null;
        const filteredSubs = menu.subs ? filterByMenuPermission(menu.subs) : menu.subs;
        if (menu.subs && menu.subs.length > 0 && filteredSubs && filteredSubs.length === 0) return null;
        return { ...menu, subs: filteredSubs };
      })
      .filter((menu): menu is NonNullable<typeof menu> => Boolean(menu));
  }, [hasMenu, noAuthList, menuCodes, enforced]);

  /** Sidebar menu: /menus permission payload is the single source of truth; filter by menu permission code only (legacy role/permissions/package privatization filtering removed) */
  useEffect(() => {
    if (!user) return
    setMenus(filterByMenuPermission(allMenus[source] || []))
  }, [source, allMenus, user, hasMenu, filterByMenuPermission, menuCodes, enforced])
  
  /** Handle menu item click and navigate to path */
  const handleMenuClick: MenuProps['onClick'] = (e) => {
    const path = e.key;
    if (path) {
      navigate(path, path === '/knowledge-base' ? { state: { resetToRoot: true } } : undefined);
      setSelectedKeys([path]);
    }
  };

  /** Convert custom menu format to Ant Design Menu items format */
  const generateMenuItems = (menuList: MenuItem[], groupNames: { name: string; name_en?: string | null }[] = []): MenuProps['items'] => {
    const items: MenuProps['items'] = [];
    const filteredMenus = menuList.filter(menu => menu.display);
    let groupCursor = 0;

    filteredMenus.forEach((menu, index) => {
      const iconKey = selectedKeys.includes(menu.path || '') ? menu.active_icon : menu.icon;
      const subs = (menu.subs || []).filter(sub => sub.display);
      const isGroup = menu.type === 'group';

      /** Leaf node - menu item without children */
      if (!subs || subs.length === 0) {
        if (menu.path) {
          items.push({
            key: menu.path,
            title: pickMenuName(menu),
            label: (
              <span data-menu-id={menu.path}>
                {pickMenuName(menu)}
              </span>
            ),
            icon: iconKey
              ? <div className={`rb:size-4 rb:bg-cover ${iconKey}`} />
              : null,
          });
        }
      } else {
        /** Node with submenu - menu item with children */
        const remoteGroup = isGroup ? groupNames[groupCursor++] : undefined;
        const menuLabel = collapsed && isGroup
          ? ''
          : remoteGroup
            ? (i18n.language === 'en' ? (remoteGroup.name_en || remoteGroup.name) : remoteGroup.name)
            : pickMenuName(menu);
        const children = generateMenuItems(subs) || [];
        items.push({
          key: `submenu-${menu.id}`,
          ...(isGroup ? { type: 'group' as const } : {}),
          title: menuLabel,
          label: menuLabel,
          icon: iconKey
            ? <div className={`rb:size-4 rb:bg-cover ${iconKey}`} />
            : null,
          children,
        });
      }

      /** Add divider after group items (except the last one) */
      if (isGroup && index < filteredMenus.length - 1) {
        items.push({ type: 'divider', key: `divider-${menu.id}` });
      }
    });

    return items;
  };

  /** Generate menu items from configuration */
  const menuItems = generateMenuItems(menus, groupNameList);
  
  /** Load menus on component mount */
  useEffect(() => {
    loadMenus(source);
  }, [loadMenus, source])

  /** Handle current path matching and update selected keys */
  useEffect(() => {
    /** Use location.pathname to get current path, ensuring consistency with routing system */
    const currentPath = location.pathname || '/';

    /** Try to find matching menu item and corresponding parent menu path */
    const findMatchingKey = (menuList: MenuItem[], parentPaths: string[] = []): { key: string | null; } => {
      for (const menu of menuList) {
        if (menu.path) {
          const menuPath = menu.path?.[0] !== '/' ? '/' + menu.path : menu.path;

          /** Exact match or path prefix match (ensure complete path segment match) */
          const isExactMatch = menuPath === currentPath;
          const isPrefixMatch = currentPath.startsWith(menuPath + '/') ||
            currentPath === menuPath;

          if (isExactMatch || isPrefixMatch) {
            return { key: menu.path };
          }
        }

        /** Recursively check submenus */
        if (menu.subs && menu.subs.length > 0) {
          const newParentPaths = [...parentPaths, `submenu-${menu.id}`];
          const found = findMatchingKey(menu.subs, newParentPaths);
          if (found.key) {
            return found;
          }
        }
      }
      return { key: null };
    };

    const { key: matchingKey } = findMatchingKey(menus);
    if (matchingKey) {
      setSelectedKeys([matchingKey]);
    } else {
      setSelectedKeys([])
    }
  }, [menus, location.pathname]);

  /** Navigate to space list and clear user cache */
  const goToSpace = () => {
    navigate('/space')
    localStorage.removeItem('user')
  }

  const { subscription, fetchSubscription } = useSubscription()
  useEffect(() => {
    if (source === 'manage' && fetchSubscription) {
      fetchSubscription()
    }
  }, [source, fetchSubscription])

  const getKeyWithLanguage = (key: string) => {
    return (i18n.language === 'en' ? `${key}_en` : key) as keyof Subscription['package_plan']
  }
  const handleViewDetail = () => {
    fetchSubscription()
      .then(res => {
        subscriptionDetailRef.current?.handleOpen(res)
      })
      .catch(() => {
        subscriptionDetailRef.current?.handleOpen(subscription)
      })
  }
  const handleSwitchSpace = () => {
    switchSpaceModalRef.current?.handleOpen()
  }

  return (
    <Sider
      width={240}
      collapsedWidth={64}
      collapsed={collapsed}
      className={styles.sider}
    >
      {/* Sidebar header with logo/workspace name and collapse toggle */}
      <div className={clsx(styles.title, {
        [styles.collapsed]: collapsed,
        'rb:flex rb:items-center rb:text-[14px]! rb:py-2!': !collapsed && source === 'space' && user.current_workspace_name,
      })}>
        {!collapsed && source === 'space' && user.current_workspace_name
          ? <Flex gap={9}>
            <Flex align="center" justify="center" className="rb:size-10 rb:rounded-xl rb:bg-primary-600 rb:text-white rb:text-[18px] rb:font-medium">{user.current_workspace_name[0]}</Flex>
            <div className="rb:w-32">
              <div className="rb:text-ellipsis rb:overflow-hidden rb:whitespace-nowrap rb:font-medium rb:text-[16px] rb:leading-5.5">{user.current_workspace_name}</div>
              <span className="rb:text-[14px] rb:text-gray-600 rb:leading-5 rb:font-regular">
                {storageType ? t(`space.${storageType}`) : null}
              </span>
            </div>
          </Flex>
          : !collapsed
            ? <Flex>
              <img src={logo} className={styles.logo}
                alt={logo} />
              {t('title')}
            </Flex>
            : null
        }
        <div className={clsx("rb:cursor-pointer rb:size-5 rb:bg-cover rb:bg-[url('@/assets/images/menuNew/menuFold.svg')]", {
          'rb:rotate-180': collapsed
        })} onClick={toggleSider}></div>
      </div>
      {/* Main navigation menu */}
      <AntMenu
        mode={mode}
        selectedKeys={selectedKeys}
        // openKeys={openKeys}
        onClick={handleMenuClick}
        items={menuItems}
        inlineCollapsed={collapsed}
        inlineIndent={10}
        className="rb:overflow-y-auto rb:flex-1! rb:border-r-0!"
      />
      {/* Return to space button for superusers */}
      {source === 'space' &&
        <Flex gap={4} vertical className="rb:my-3! rb:mx-3!">
          <Divider className="rb:mb-2.5! rb:mt-0! rb:border-gray-400! rb:mx-2! rb:min-w-[calc(100%-20px)]! rb:w-[calc(100%-20px)]!" />
          <Flex
            gap={8}
            align="center"
            justify="start"
            onClick={handleSwitchSpace}
            className="rb:p-2.5! rb:text-[13px] rb:hover:bg-[rgba(223,228,237,0.5)] rb:rounded-lg rb:leading-3.5 rb:font-regular rb:text-center rb:cursor-pointer"
          >
            <div className="rb:cursor-pointer rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/menuNew/switch.svg')]"></div>
            {collapsed ? null : t('common.switchSpace')}
          </Flex>
          {user?.is_superuser &&
            <Flex
              gap={8}
              align="center"
              justify="start"
              onClick={goToSpace}
              className="rb:p-2.5! rb:text-[13px] rb:hover:bg-[rgba(223,228,237,0.5)] rb:rounded-lg rb:leading-3.5 rb:font-regular rb:text-center rb:cursor-pointer"
            >
              <div className="rb:cursor-pointer rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/menuNew/return.svg')]"></div>
              {collapsed ? null : t('common.returnToSpace')}
            </Flex>
          }
        </Flex>
      }
      {source === 'manage' && subscription && !collapsed &&
        <div className="rb:mb-3 rb:ml-3 rb:mr-3 rb:py-3 rb:bg-cover rb:bg-[url('@/assets/images/menuNew/package_bg.png')] rb:overflow-hidden rb:rounded-xl">
          <Flex align="center" justify="space-between" className="rb:px-3!">
            <div className="rb:h-4.5 rb:flex-1 rb:truncate rb:text-[13px] rb:font-medium rb:leading-4.5">
              {subscription.package_plan?.[getKeyWithLanguage('name')]}
            </div>

            {subscription.expired_at &&
              <div className="rb:text-[10px] rb:text-gray-600">
                {formatDateTime(subscription.expired_at, 'YYYY-MM-DD')}
                {t('package.expired')}
              </div>
            }
          </Flex>

          <div className="rb:grid rb:grid-cols-4 rb:mt-4">
            {['workspace_quota', 'skill_quota', 'app_quota', 'model_quota'].map(key => (
              <div key={key} className="rb:text-center">
                <div className="rb:text-[13px] rb:font-[MiSans-Semibold] rb:font-semibold">{subscription.quotas?.[key as keyof typeof subscription.quotas] ?? t('package.noLimit')}</div>
                <div className="rb:mt-1 rb:text-gray-600 rb:text-[10px] rb:leading-3.5">{t(`index.${key}`)}</div>
              </div>
            ))}
          </div>
          <Flex align="center" justify="center" className="rb:mt-4! rb:border rb:p-2! rb:text-[12px] rb:leading-4 rb:mx-3! rb:rounded-lg rb:cursor-pointer"
            onClick={handleViewDetail}
          >
            {t('package.viewDetail')}
            <div className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/index/arrow_right_dark.svg')]"></div>
          </Flex>
        </div>
      }

      <SubscriptionDetailModal
        ref={subscriptionDetailRef}
        currentPackage={subscription}
      />
      <SwitchSpaceModal
        ref={switchSpaceModalRef}
      />
    </Sider>
  );
};

export default Menu;