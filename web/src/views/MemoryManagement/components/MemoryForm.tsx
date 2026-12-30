/**
 * Memory Form Component
 * Modal form for creating and editing memory configurations
 */

import { forwardRef, useImperativeHandle, useState } from 'react';
import { Form, Input, App } from 'antd';
import { useTranslation } from 'react-i18next';

import type { MemoryFormData, Memory, MemoryFormRef } from '../types';
import RbModal from '@/components/RbModal'
import { createMemoryConfig, updateMemoryConfig } from '@/api/memory'
import { stringRegExp } from '@/utils/validator';
import { usePermission } from '@/hooks/usePermission';

const FormItem = Form.Item;

/**
 * Component props
 */
interface MemoryFormProps {
  refresh: () => void;
}

const MemoryForm = forwardRef<MemoryFormRef, MemoryFormProps>(({
  refresh
}, ref) => {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const { hasAction } = usePermission();
  const [visible, setVisible] = useState(false);
  const [editingMemory, setEditingMemory] = useState<Memory | null>(null);
  const [form] = Form.useForm<MemoryFormData>();
  const [loading, setLoading] = useState(false);

  const values = Form.useWatch([], form);

  /** Close modal and reset form */
  const handleClose = () => {
    setVisible(false);
    setEditingMemory(null);
    form.resetFields();
    setLoading(false);
  };

  /** Open modal with optional data */
  const handleOpen = (memory?: Memory | null) => {
    const action = memory ? 'business.memory:update_config' : 'business.memory:create_config'
    if (!hasAction(action)) return
    if (memory) {
      setEditingMemory(memory);
      /** Set form values */
      form.setFieldsValue({
        config_name: memory.config_name,
        config_desc: memory.config_desc,
      });
    } else {
      form.resetFields();
    }
    setVisible(true);
  };
  /** Save configuration */
  const handleSave = () => {
    const action = editingMemory ? 'business.memory:update_config' : 'business.memory:create_config'
    if (!hasAction(action)) return
    form
      .validateFields()
      .then(() => {
        setLoading(true)
        const response = editingMemory?.config_id ? updateMemoryConfig({
          config_id: editingMemory.config_id,
          ...values
        }) :createMemoryConfig(values)
          response.then(() => {
            if (refresh) {
              refresh();
            }
            handleClose()
            message.success(editingMemory?.config_id ? t('common.updateSuccess') : t('common.createSuccess'))
          }).finally(() => {
            setLoading(false)
          })
      })
      .catch((err) => {
        console.log('err', err)
      });
  }

  /** Expose methods to parent component */
  useImperativeHandle(ref, () => ({
    handleOpen,
    handleClose
  }));

  return (
    <RbModal
      title={editingMemory ? t('memory.editConfiguration') : t('memory.createConfiguration')}
      open={visible}
      onCancel={handleClose}
      okText={t('common.save')}
      onOk={handleSave}
      confirmLoading={loading}
    >
      <Form
        form={form}
        layout="vertical"
      >
        <FormItem
          name="config_name"
          label={t('memory.configurationName')}
          rules={[
            { required: true, message: t('common.pleaseEnter') },
            { max: 50 },
            { pattern: stringRegExp, message: t('common.nameInvalid') },
          ]}
        >
          <Input placeholder={t('common.pleaseEnter')} />
        </FormItem>
        
        <FormItem
          name="config_desc"
          label={t('memory.desc')}
          rules={[{ max: 500 }]}
        >
          <Input.TextArea placeholder={t('common.pleaseEnter')} />
        </FormItem>
      </Form>
    </RbModal>
  );
});

export default MemoryForm;