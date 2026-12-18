/*
 * @Description: User management page - user list, search / filter, detail drawer, create user
 */
/**
 * User Management Page
 * Lists enterprise users with search, status/space filters, a detail drawer
 * (space permissions) and user creation.
 */

import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Avatar, Button, Flex, Select, Tooltip } from 'antd';
import { useTranslation } from 'react-i18next';
import type { ColumnsType } from 'antd/es/table';

import CreateModal from './components/CreateModal';
import UserDetailDrawer from './components/UserDetailDrawer';
import type { CreateModalRef, User, UserDetailDrawerRef } from './types';
import Table, { type TableRef } from '@/components/Table';
import SearchInput from '@/components/SearchInput';
import StatusTag from '@/components/StatusTag';
import { getUserListUrl } from '@/api/user';
import { getWorkspaces } from '@/api/workspaces';
import { formatDateTime } from '@/utils/format';
import { useUser } from '@/store/user';
import { usePermission } from '@/hooks/usePermission';

interface WorkspaceOption {
  value: string;
  label: string;
}

const UserManagement: React.FC = () => {
  const { t } = useTranslation();
  const currentUser = useUser((state) => state.user);
  const { hasAction } = usePermission();

  const createModalRef = useRef<CreateModalRef>(null);
  const detailDrawerRef = useRef<UserDetailDrawerRef>(null);
  const tableRef = useRef<TableRef>(null);

  const [keyword, setKeyword] = useState('');
  const [statusFilter, setStatusFilter] = useState<string>('all');
  const [spaceFilter, setSpaceFilter] = useState<string>('all');
  const [workspaceOptions, setWorkspaceOptions] = useState<WorkspaceOption[]>([]);

  /** Load workspace options for the space filter */
  useEffect(() => {
    getWorkspaces()
      .then((res) => {
        const list = Array.isArray(res) ? res : [];
        setWorkspaceOptions(list.map((w: { id: string; name: string }) => ({ value: w.id, label: w.name })));
      })
      .catch(() => {
        setWorkspaceOptions([]);
      });
  }, []);

  /** Query params passed to the list API */
  const apiParams = useMemo(
    () => ({
      keyword: keyword || undefined,
      is_active: statusFilter === 'all' ? undefined : statusFilter === 'active',
      workspace_id: spaceFilter === 'all' ? undefined : spaceFilter,
    }),
    [keyword, statusFilter, spaceFilter]
  );

  /** Open create user modal */
  const handleCreate = () => {
    createModalRef.current?.handleOpen();
  };

  /** Refresh table data */
  const refreshTable = () => {
    tableRef.current?.loadData();
  };

  /** Open user detail drawer */
  const handleViewDetail = (user: User) => {
    detailDrawerRef.current?.open(user);
  };

  /** Render space permission summary for the role / space column */
  const renderSpaceSummary = (record: User) => {
    if (record.is_superuser) {
      return <span className="rb:text-[13px] rb:text-gray-600">{t('user.tenantAdmin')}</span>;
    }
    const summary = record.space_summary || [];
    const adminCount = summary.filter((s) => s.role === 'manager').length;
    const memberCount = summary.filter((s) => s.role === 'member').length;
    if (adminCount === 0 && memberCount === 0) {
      return <span className="rb:text-[13px] rb:text-gray-600">{t('user.unassignedSpace')}</span>;
    }
    return (
      <Flex vertical gap={2}>
        {adminCount > 0 && (
          <span className="rb:text-[13px] rb:text-gray-800">{t('user.spaceAdminCount', { count: adminCount })}</span>
        )}
        {memberCount > 0 && (
          <span className="rb:text-[13px] rb:text-gray-800">{t('user.spaceMemberCount', { count: memberCount })}</span>
        )}
      </Flex>
    );
  };

  /** Table column configuration */
  const columns: ColumnsType<User> = [
    {
      title: t('user.usernameOrEmail'),
      key: 'user',
      width: 240,
      render: (_, record) => (
        <Flex align="center" gap={10}>
          <Avatar size={32} className="rb:bg-[#155EEF] rb:font-medium rb:shrink-0!">
            {(record.username || '?').charAt(0)}
          </Avatar>
          <Flex vertical className="rb:flex-1 rb:min-w-0!">
            <Flex align="center">
              <Tooltip title={record.username}>
                <span className="rb:text-[13px] rb:text-gray-800 rb:leading-5 rb:wrap-break-word rb:line-clamp-1">
                  {record.username}
                </span>
              </Tooltip>
              {currentUser?.id && currentUser.id === record.id && (
                <span className="rb:text-gray-600 rb:shrink-0">( {t('user.you')} )</span>
              )}
            </Flex>
            <span className="rb:text-[12px] rb:text-gray-600 rb:leading-4">{record.email}</span>
          </Flex>
        </Flex>
      ),
    },
    {
      title: t('user.roleAndSpace'),
      key: 'space_permission',
      width: 180,
      render: (_, record) => renderSpaceSummary(record),
    },
    {
      title: t('user.accountStatus'),
      dataIndex: 'is_active',
      key: 'is_active',
      width: 100,
      render: (isActive: boolean) => (
        <StatusTag
          text={isActive ? t('user.enabled') : t('user.statusDisabled')}
          status={isActive ? 'success' : 'error'}
        />
      ),
    },
    {
      title: t('user.lastLoginTime'),
      dataIndex: 'last_login_at',
      key: 'last_login_at',
      width: 170,
      render: (lastLoginAt: string | number | null) =>
        lastLoginAt ? formatDateTime(lastLoginAt, 'YYYY-MM-DD HH:mm:ss') : '-',
    },
    {
      title: t('common.operation'),
      key: 'action',
      width: 100,
      render: (_, record) => (
        <Button type="link" onClick={() => handleViewDetail(record as User)}>
          {t('common.viewDetail')}
        </Button>
      ),
    },
  ];

  const statusOptions = [
    { value: 'all', label: t('user.allStatus') },
    { value: 'active', label: t('user.enabled') },
    { value: 'disabled', label: t('user.statusDisabled') },
  ];

  const spaceFilterOptions = [
    { value: 'all', label: t('user.allSpaces') },
    ...workspaceOptions,
    { value: '__unassigned__', label: t('user.unassignedSpace') },
  ];

  return (
    <Flex vertical className="rb:h-full! rb:overflow-hidden rb:bg-white rb:rounded-lg rb:px-3! rb:pt-3!">
      {/* Header */}
      <Flex vertical className="rb:pb-4! rb:shrink-0">
        <div className="rb:text-[18px] rb:font-bold rb:text-gray-800 rb:leading-6">{t('user.userManagement')}</div>
        <div className="rb:text-[13px] rb:text-gray-600 rb:mt-1">{t('user.userManagementDesc')}</div>
        <Flex justify="space-between" align="center" gap={12} className="rb:mt-4!" wrap>
          <Flex align="center" gap={12} wrap>
            <SearchInput variant="outlined" placeholder={t('user.searchUsernameOrEmail')} onSearch={setKeyword} />
            <Select
              value={statusFilter}
              onChange={setStatusFilter}
              options={statusOptions}
              className="rb:w-32"
            />
            <Select
              value={spaceFilter}
              onChange={setSpaceFilter}
              options={spaceFilterOptions}
              className="rb:w-40"
            />
          </Flex>
          {hasAction('tenant.settings_users:create') && (
            <Button type="primary" onClick={handleCreate}>
              {t('user.createUser')}
            </Button>
          )}
        </Flex>
      </Flex>

      {/* Table */}
      <div className="rb:flex-1 rb:overflow-hidden">
        <Table<User>
          ref={tableRef}
          apiUrl={getUserListUrl}
          apiParams={apiParams}
          columns={columns}
          rowKey="id"
          fillHeight={true}
        />
      </div>

      <CreateModal ref={createModalRef} refreshTable={refreshTable} />
      <UserDetailDrawer ref={detailDrawerRef} onRefresh={refreshTable} />
    </Flex>
  );
};

export default UserManagement;
