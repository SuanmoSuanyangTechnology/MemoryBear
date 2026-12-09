/*
 * @Description: Create user drawer - username / email / initial password / role / space
 */
/**
 * Create User Drawer
 * Creates a user with username, email, password, role and (for non-tenant
 * roles) an initial space assignment.
 */

import { forwardRef, useImperativeHandle, useState } from 'react';
import { Button, Flex, Form, Input, Select, App } from 'antd';
import { useTranslation } from 'react-i18next';

import type { CreateModalRef, CreateUserFormData, CreateModalData } from '../types';
import RbDrawer from '@/components/RbDrawer';
import WorkspaceSelect from '@/components/WorkspaceSelect';
import { addUser } from '@/api/user';
import { addWorkspaceMember } from '@/api/member';

interface CreateModalProps {
  refreshTable: () => void;
}

const CreateModal = forwardRef<CreateModalRef, CreateModalProps>(({ refreshTable }, ref) => {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const [visible, setVisible] = useState(false);
  const [loading, setLoading] = useState(false);
  const [form] = Form.useForm<CreateUserFormData>();

  const role = Form.useWatch('role', form);

  /** Close drawer and reset form */
  const handleClose = () => {
    setVisible(false);
    form.resetFields();
    setLoading(false);
  };

  /** Open drawer */
  const handleOpen = () => {
    form.resetFields();
    setVisible(true);
  };

  /** Save user */
  const handleSave = () => {
    form
      .validateFields()
      .then(() => {
        const values = form.getFieldsValue();
        setLoading(true);
        // Tenant admin is created via superuser API; other roles create an
        // account and immediately join the selected space.
        const request =
          values.role === 'tenant'
            ? addUser({ email: values.email, username: values.username, password: values.password } as CreateModalData)
            : addWorkspaceMember(values.workspace_id as string, {
                user: { email: values.email, username: values.username, password: values.password },
                role: values.role,
              });

        request
          .then(() => {
            setLoading(false);
            refreshTable();
            handleClose();
            message.success(t('common.createSuccess'));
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
    handleOpen,
    handleClose,
  }));

  const isTenant = role === 'tenant';

  const footer = (
    <Flex gap={8} justify="flex-end">
      <Button onClick={handleClose}>{t('common.cancel')}</Button>
      <Button type="primary" loading={loading} onClick={handleSave}>
        {t('user.create')}
      </Button>
    </Flex>
  );

  return (
    <RbDrawer title={t('user.createUser')} open={visible} onClose={handleClose} width={480} footer={footer}>
      <Form form={form} layout="horizontal" labelCol={{span: 6}} labelAlign="left" initialValues={{ role: 'member' }}>
        <Form.Item
          name="username"
          label={t('user.username')}
          rules={[{ required: true, message: t('common.pleaseEnter') }]}
        >
          <Input placeholder={t('user.usernamePlaceholder')} />
        </Form.Item>

        <Form.Item
          name="email"
          label={t('user.email')}
          rules={[
            { required: true, message: t('common.pleaseEnter') },
            { type: 'email', message: t('user.emailFormatError') },
          ]}
        >
          <Input placeholder={t('user.emailPlaceholder')} />
        </Form.Item>

        <Form.Item
          name="password"
          label={t('user.initialPassword')}
          rules={[
            { required: true, message: t('common.pleaseEnter') },
            { min: 6, message: t('user.passwordRule') },
          ]}
        >
          <Input placeholder={t('user.initialPasswordPlaceholder')} />
        </Form.Item>

        <Form.Item name="role" label={t('user.role')} rules={[{ required: true, message: t('common.select') }]}>
          <Select
            options={[
              { value: 'tenant', label: t('user.tenantAdmin') },
              { value: 'manager', label: t('user.spaceAdmin') },
              { value: 'member', label: t('user.spaceMember') },
            ]}
          />
        </Form.Item>

        {!isTenant && (
          <Form.Item
            name="workspace_id"
            label={t('user.belongSpace')}
            rules={[{ required: true, message: t('common.select') }]}
          >
            <WorkspaceSelect autoSelectFirst placeholder={t('user.selectSpace')} />
          </Form.Item>
        )}

        <div className="rb:text-[12px] rb:text-gray-600">{t('user.createUserDesc')}</div>
      </Form>
    </RbDrawer>
  );
});

export default CreateModal;
