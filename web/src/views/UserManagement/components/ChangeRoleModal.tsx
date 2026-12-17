/*
 * @Description: Change role modal - change the user's role within the selected space
 */
/**
 * Change Role Modal
 * Changes a user's role within a single space (manager / member).
 */

import { forwardRef, useImperativeHandle, useRef, useState } from 'react';
import { Form, Select, App } from 'antd';
import { useTranslation } from 'react-i18next';

import type { ChangeRoleModalRef, UserWorkspace } from '../types';
import RbModal from '@/components/RbModal';
import { updateMember } from '@/api/member';

const ChangeRoleModal = forwardRef<ChangeRoleModalRef>((_props, ref) => {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const [visible, setVisible] = useState(false);
  const [loading, setLoading] = useState(false);
  const [form] = Form.useForm<{ role: 'manager' | 'member' }>();
  const [username, setUsername] = useState('');
  const [spaceName, setSpaceName] = useState('');
  const workspaceRef = useRef<UserWorkspace | null>(null);
  const onSuccessRef = useRef<(() => void) | undefined>(undefined);

  /** Open modal */
  const handleOpen = (workspace: UserWorkspace, username: string, onSuccess?: () => void) => {
    workspaceRef.current = workspace;
    onSuccessRef.current = onSuccess;
    setUsername(username);
    setSpaceName(workspace.name);
    form.setFieldsValue({ role: workspace.role });
    setVisible(true);
  };

  /** Close modal and reset form */
  const handleClose = () => {
    setVisible(false);
    form.resetFields();
    setLoading(false);
  };

  /** Save role change */
  const handleSave = () => {
    form
      .validateFields()
      .then(() => {
        const workspace = workspaceRef.current;
        if (!workspace) return;
        setLoading(true);
        updateMember({ id: workspace.member_id as string, role: form.getFieldValue('role') })
          .then(() => {
            setLoading(false);
            message.success(t('common.operationSuccess'));
            handleClose();
            onSuccessRef.current?.();
          })
          .catch(() => {
            setLoading(false);
          });
      })
      .catch(() => {
        // validation failed
      });
  };

  useImperativeHandle(ref, () => ({
    open: handleOpen,
  }));

  return (
    <RbModal
      title={t('user.changeRole')}
      open={visible}
      onCancel={handleClose}
      okText={t('user.saveChange')}
      onOk={handleSave}
      confirmLoading={loading}
      forceRender
    >
      <div className="rb:mb-4 rb:px-3 rb:py-2.5 rb:rounded-md rb:bg-[#F7F8FA] rb:text-[13px] rb:text-gray-600">
        {username} · {spaceName}
      </div>
      <Form form={form} layout="vertical">
        <Form.Item
          name="role"
          label={t('user.spaceRole')}
          extra={t('user.changeRoleDesc')}
          rules={[{ required: true, message: t('common.select') }]}
        >
          <Select
            options={[
              { value: 'manager', label: t('user.spaceAdmin') },
              { value: 'member', label: t('user.spaceMember') },
            ]}
          />
        </Form.Item>
      </Form>
    </RbModal>
  );
});

export default ChangeRoleModal;
