/*
 * @Description: User detail drawer - basic info + space permissions + disable / reset password
 */
/**
 * User Detail Drawer
 * Shows user basic info and space permissions; supports assigning spaces,
 * changing roles, removing from spaces, enable/disable and password reset.
 */

import { forwardRef, useImperativeHandle, useRef, useState } from 'react';
import { App, Button, Flex, Spin } from 'antd';
import { useTranslation } from 'react-i18next';

import type {
  UserDetailDrawerRef,
  User,
  UserDetail,
  UserWorkspace,
  AssignWorkspaceModalRef,
  ChangeRoleModalRef,
  ResetPasswordModalRef,
} from '../types';
import Empty from '@/components/Empty';
import RbDrawer from '@/components/RbDrawer';
import StatusTag from '@/components/StatusTag';
import Tag from '@/components/Tag';
import { getUserDetail, getUserWorkspaces, deleteUser, enableUser } from '@/api/user';
import { deleteMember } from '@/api/member';
import { useUser } from '@/store/user';
import { usePermission } from '@/hooks/usePermission';
import { formatDateTime } from '@/utils/format';
import AssignWorkspaceModal from './AssignWorkspaceModal';
import ChangeRoleModal from './ChangeRoleModal';
import ResetPasswordModal from './ResetPasswordModal';

interface UserDetailDrawerProps {
  /** Called after any mutation to refresh the list page */
  onRefresh: () => void;
}

const UserDetailDrawer = forwardRef<UserDetailDrawerRef, UserDetailDrawerProps>(({ onRefresh }, ref) => {
  const { t } = useTranslation();
  const { message, modal } = App.useApp();
  const { user: currentUser } = useUser();
  const { hasAction } = usePermission();
  const [visible, setVisible] = useState(false);
  const [loading, setLoading] = useState(false);
  const [detail, setDetail] = useState<UserDetail | null>(null);
  const [workspaces, setWorkspaces] = useState<UserWorkspace[]>([]);
  const currentUserRef = useRef<User | null>(null);

  const assignModalRef = useRef<AssignWorkspaceModalRef>(null);
  const changeRoleModalRef = useRef<ChangeRoleModalRef>(null);
  const resetPasswordModalRef = useRef<ResetPasswordModalRef>(null);

  /** Fetch detail and workspaces */
  const loadData = (userId: string) => {
    setLoading(true);
    Promise.all([getUserDetail(userId), getUserWorkspaces(userId)])
      .then(([detailRes, workspacesRes]) => {
        setDetail(detailRes as UserDetail);
        setWorkspaces(Array.isArray(workspacesRes) ? (workspacesRes as UserWorkspace[]) : []);
      })
      .catch(() => {
        // request interceptor already notified
      })
      .finally(() => {
        setLoading(false);
      });
  };

  /** Refresh drawer data and notify list */
  const refresh = () => {
    if (currentUserRef.current) {
      loadData(currentUserRef.current.id);
    }
    onRefresh();
  };

  /** Open drawer */
  const handleOpen = (user: User) => {
    currentUserRef.current = user;
    setVisible(true);
    loadData(user.id);
  };

  /** Close drawer */
  const handleClose = () => {
    setVisible(false);
    setDetail(null);
    setWorkspaces([]);
  };

  /** Enable / disable user */
  const handleChangeStatus = () => {
    if (!detail) return;
    const isActive = detail.is_active;
    modal.confirm({
      title: t(isActive ? 'user.disable' : 'user.enable'),
      content: t(isActive ? 'user.disableConfirmContent' : 'user.enableConfirmContent', { name: detail.username }),
      okText: t(isActive ? 'user.disable' : 'user.enable'),
      cancelText: t('common.cancel'),
      okType: isActive ? 'danger' : 'primary',
      onOk: () => {
        const request = isActive ? deleteUser(detail.id) : enableUser(detail.id);
        return request
          .then(() => {
            message.success(t(isActive ? 'user.disabledConfirmSuccess' : 'user.enabledConfirmSuccess'));
            refresh();
          })
          .catch(() => {
            // request interceptor already notified
          });
      },
    });
  };

  /** Open reset password modal */
  const handleResetPassword = () => {
    if (currentUserRef.current) {
      resetPasswordModalRef.current?.handleOpen(currentUserRef.current);
    }
  };

  /** Open assign space modal */
  const handleAssignSpace = () => {
    if (!detail) return;
    const excludeIds = workspaces.map((w) => w.workspace_id);
    assignModalRef.current?.open(detail.id, detail.username, detail.email, excludeIds, refresh);
  };

  /** Open change role modal */
  const handleChangeRole = (workspace: UserWorkspace) => {
    if (!detail) return;
    changeRoleModalRef.current?.open(workspace, detail.username, refresh);
  };

  /** Remove user from a space */
  const handleRemove = (workspace: UserWorkspace) => {
    modal.confirm({
      title: t('user.removeSpace'),
      content: t('user.removeSpaceDesc', { name: detail?.username ?? '', space: workspace.name }),
      okText: t('user.confirmRemove'),
      cancelText: t('common.cancel'),
      okType: 'danger',
      onOk: () => {
        return deleteMember(workspace.member_id as string)
          .then(() => {
            message.success(t('common.operationSuccess'));
            refresh();
          })
          .catch(() => {
            // request interceptor already notified
          });
      },
    });
  };

  useImperativeHandle(ref, () => ({
    open: handleOpen,
  }));

  /** Render a label-value row */
  const renderField = (label: string, value: React.ReactNode) => (
    <Flex justify="space-between" align="flex-start" className="rb:py-2">
      <span className="rb:text-[13px] rb:text-gray-600 rb:shrink-0 rb:mr-4">{label}</span>
      <span className="rb:text-[13px] rb:text-gray-800 rb:text-right rb:break-all">{value}</span>
    </Flex>
  );

  const roleTag = (role: string) =>
    role === 'manager' ? (
      <Tag color="warning">{t('user.spaceAdmin')}</Tag>
    ) : (
      <Tag color="processing">{t('user.spaceMember')}</Tag>
    );

  const isSelf = detail?.id === currentUser.id;

  const footer = (
    <Flex gap={12}>
      {!isSelf && hasAction('tenant.settings_users:toggle_active') && (
        <Button danger={detail?.is_active} type="link" onClick={handleChangeStatus}>
          {t(detail?.is_active ? 'user.disable' : 'user.enable')}
        </Button>
      )}
      {hasAction('tenant.settings_users:reset_password') && (
        <Button type="link" onClick={handleResetPassword}>{t('user.resetPassword')}</Button>
      )}
      <Button className="rb:ml-auto!" onClick={handleClose}>{t('user.close')}</Button>
    </Flex>
  );

  return (
    <>
      <RbDrawer title={t('user.userDetail')} open={visible} onClose={handleClose} width={600} footer={footer}>
        {loading || !detail ? (
          <Flex justify="center" align="center" className="rb:h-full">
            <Spin />
          </Flex>
        ) : (
          <Flex vertical gap={15} className="rb:h-full rb:overflow-y-auto">
            {renderField(t('user.username'), detail.username)}
            {renderField(t('user.email'), detail.email)}
            {renderField(t('user.userId'), detail.id)}
            {renderField(
              t('user.accountStatus'),
              <StatusTag
                text={detail.is_active ? t('user.enabled') : t('user.statusDisabled')}
                status={detail.is_active ? 'success' : 'error'}
              />
            )}
            {renderField(t('user.createTime'), formatDateTime(detail.created_at, 'YYYY-MM-DD HH:mm:ss'))}
            {renderField(
              t('user.lastLoginTime'),
              detail.last_login_at ? formatDateTime(detail.last_login_at, 'YYYY-MM-DD HH:mm:ss') : '-'
            )}

            <Flex justify="space-between" align="center" className="rb:mt-3!">
              <span className="rb:text-[14px] rb:font-bold rb:text-gray-800">{t('user.spacePermission')}</span>
              {!detail.is_superuser && hasAction('tenant.settings_users:assign') && (
                <Button onClick={handleAssignSpace}>
                  {t('user.assignSpace')}
                </Button>
              )}
            </Flex>

            {detail.is_superuser ? (
              <div className="rb:mb-4 rb:px-3 rb:py-2.5 rb:rounded-md rb:bg-[#F7F8FA] rb:text-[13px] rb:text-gray-600">
                {t('user.tenantAdmin')}
              </div>
            ) : workspaces.length === 0 ? (
              <Empty size={88} subTitle={t('user.unassignedSpace')} />
            ) : (
              <Flex vertical gap={12}>
                {workspaces.map((workspace) => (
                  <Flex
                    key={workspace.workspace_id}
                    justify="space-between"
                    align="center"
                    className="rb:px-3! rb:py-2! rb:rounded-md rb:bg-[#F7F8FA]"
                  >
                    <Flex align="center" gap={8}>
                      <span className="rb:text-[13px] rb:text-gray-800">{workspace.name}</span>
                      {roleTag(workspace.role)}
                    </Flex>
                    <Flex>
                      {hasAction('tenant.settings_users:role_update') && (
                        <Button type="link" className="rb:text-[12px]!" onClick={() => handleChangeRole(workspace)}>
                          {t('user.changeRole')}
                        </Button>
                      )}
                      {hasAction('tenant.settings_users:remove') && (
                        <Button type="link" className="rb:text-[12px]!" danger onClick={() => handleRemove(workspace)}>
                          {t('user.remove')}
                        </Button>
                      )}
                    </Flex>
                  </Flex>
                ))}
              </Flex>
            )}
          </Flex>
        )}
        <AssignWorkspaceModal ref={assignModalRef} />
        <ChangeRoleModal ref={changeRoleModalRef} />
        <ResetPasswordModal ref={resetPasswordModalRef} />
      </RbDrawer>

    </>
  );
});

export default UserDetailDrawer;
