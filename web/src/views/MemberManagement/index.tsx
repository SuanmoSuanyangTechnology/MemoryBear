/**
 * Member Management Page
 * Manages workspace members with invite, edit, and delete functionality
 */

import React, { useRef } from 'react';
import { Button, Space } from 'antd';
import { useTranslation } from 'react-i18next';
import type { ColumnsType } from 'antd/es/table';

import { deleteMember, memberListUrl } from '@/api/member';
import MemberModal from './components/MemberModal';
import type { Member, MemberModalRef } from './types'
import Tag from '@/components/Tag';
import Table, { type TableRef } from '@/components/Table'
import { formatDateTime } from '@/utils/format';
import TablePageLayout from '@/components/TablePageLayout';
import useDeleteConfirm from '@/hooks/useDeleteConfirm';
import { usePermission } from '@/hooks/usePermission';

/**
 * Member management main component
 */
const MemberManagement: React.FC = () => {
  const { t } = useTranslation();
  const deleteConfirm = useDeleteConfirm();
  const { hasAction } = usePermission();
  const memberFormRef = useRef<MemberModalRef>(null);
  const tableRef = useRef<TableRef>(null);

  /** Open member modal for create or edit */
  const handleEdit = (member?: Member) => {
    if (memberFormRef.current) {
      memberFormRef.current.handleOpen(member);   
    }
  }

  /** Refresh member list */
  const refreshTable = () => {
    tableRef.current?.loadData()
  }

  /** Delete member with confirmation */
  const handleDelete = (member: Member) => {
    deleteConfirm({
      name: member.username,
      onOk: () => deleteMember(member.id).then(refreshTable),
    });
  };

  /** Table column configuration */
  const columns: ColumnsType<Member> = [
    {
      title: t('member.username'),
      dataIndex: 'username',
      key: 'username',
    },
    {
      title: t('member.account'),
      dataIndex: 'account',
      key: 'account',
    },
    {
      title: t('member.role'),
      dataIndex: 'role',
      key: 'role',
      render: (role: string) => {
        return <Tag color={role === 'member' ? 'processing' : 'error'}>{t(`member.${role}`)}</Tag>
      },
    },
    {
      title: t('member.lastLoginTime'), 
      dataIndex: 'last_login_at',
      key: 'last_login_at',
      render: (last_login_at: string) => formatDateTime(last_login_at, 'YYYY-MM-DD HH:mm:ss'),
    },
    ...(hasAction('tenant.settings_members:role_update') || hasAction('tenant.settings_members:remove')
      ? [{
        title: t('common.operation'),
        key: 'action',
        render: (_: unknown, record: Member) => (
          <Space size="large">
            {hasAction('tenant.settings_members:role_update') && (
              <Button type="link" onClick={() => handleEdit(record)}>
                {t('common.edit')}
              </Button>
            )}
            {hasAction('tenant.settings_members:remove') && (
              <Button type="link" danger onClick={() => handleDelete(record)}>
                {t('common.delete')}
              </Button>
            )}
          </Space>
        ),
      }]
      : []),
  ];

  return (
    <TablePageLayout
      title={t('member.memberList')}
      extra={hasAction('tenant.settings_members:invite') ? <Button type="primary" onClick={() => handleEdit()}>+ {t('member.createMember')}</Button> : null}
    >
      <Table<Member>
        ref={tableRef}
        apiUrl={memberListUrl}
        columns={columns}
        rowKey="id"
        pagination={false}
        fillHeight={true}
      />

      <MemberModal
        ref={memberFormRef}
        refreshTable={refreshTable}
      />
    </TablePageLayout>
  );
};

export default MemberManagement;
