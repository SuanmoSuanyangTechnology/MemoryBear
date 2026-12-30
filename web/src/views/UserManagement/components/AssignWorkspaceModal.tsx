/*
 * @Description: Assign workspace modal - add an additional workspace to an existing user
 */
/**
 * Assign Workspace Modal
 * Assigns an additional workspace (with a role) to an existing user.
 * Tenant super admin may assign manager / member; space manager only member.
 */

import { forwardRef, useImperativeHandle, useRef, useState } from 'react';
import { Form, Select, App } from 'antd';
import { useTranslation } from 'react-i18next';

import type { AssignWorkspaceModalRef } from '../types';
import RbModal from '@/components/RbModal';
import WorkspaceSelect from '@/components/WorkspaceSelect';
import { assignWorkspace } from '@/api/user';

const AssignWorkspaceModal = forwardRef<AssignWorkspaceModalRef>((_props, ref) => {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const [visible, setVisible] = useState(false);
  const [loading, setLoading] = useState(false);
  const [form] = Form.useForm<{ workspace_id?: string; role: 'manager' | 'member' }>();
  const [excludeIds, setExcludeIds] = useState<string[]>([]);
  const [username, setUsername] = useState('');
  const [email, setEmail] = useState('');
  const userIdRef = useRef<string>('');
  const onSuccessRef = useRef<(() => void) | undefined>(undefined);

  /** Open modal */
  const handleOpen = (
    userId: string,
    username: string,
    email: string,
    excludeWorkspaceIds: string[],
    onSuccess?: () => void
  ) => {
    userIdRef.current = userId;
    onSuccessRef.current = onSuccess;
    setUsername(username);
    setEmail(email);
    form.resetFields();
    setExcludeIds(excludeWorkspaceIds);
    setVisible(true);
  };

  /** Close modal and reset form */
  const handleClose = () => {
    setVisible(false);
    form.resetFields();
    setLoading(false);
  };

  /** Save assignment */
  const handleSave = () => {
    form
      .validateFields()
      .then(() => {
        const values = form.getFieldsValue();
        setLoading(true);
        assignWorkspace(userIdRef.current, {
          workspace_id: values.workspace_id as string,
          role: values.role,
        })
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
      title={t('user.assignSpace')}
      open={visible}
      onCancel={handleClose}
      okText={t('user.assignSpace')}
      onOk={handleSave}
      confirmLoading={loading}
      forceRender
    >
      <div className="rb:mb-4 rb:px-3 rb:py-2.5 rb:rounded-md rb:bg-[#F7F8FA] rb:text-[13px] rb:text-gray-600">
        {username} · {email}
      </div>

      <Form form={form} layout="vertical" initialValues={{ role: 'member' }}>
        <Form.Item
          name="workspace_id"
          label={t('user.space')}
          rules={[{ required: true, message: t('common.select') }]}
        >
          <WorkspaceSelect autoSelectFirst excludeIds={excludeIds} placeholder={t('user.selectSpace')} />
        </Form.Item>

        <Form.Item
          name="role"
          label={t('user.spaceRole')}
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

export default AssignWorkspaceModal;
