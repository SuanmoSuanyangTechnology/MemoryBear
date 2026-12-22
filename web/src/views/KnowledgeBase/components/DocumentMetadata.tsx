import { useState, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Input, InputNumber, Space, App, Form, DatePicker, Tooltip, Flex } from 'antd';
import dayjs from 'dayjs';

import Empty from '@/components/Empty';
import type { MetadataField } from '../types';
import { getDocumentMetadata, updateDocumentMetadata } from '@/api/knowledgeBase';
import { formatDateTime } from '@/utils/format';

interface DocumentMetadataProps {
  documentId: string;
  knowledgeBaseId: string;
}

const DocumentMetadata: React.FC<DocumentMetadataProps> = ({ documentId }) => {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const [form] = Form.useForm();
  const [documentMetadataFields, setDocumentMetadataFields] = useState<MetadataField[]>([]);
  const [documentMetadata, setDocumentMetadata] = useState<Record<string, any>>({});
  const [isSaving, setIsSaving] = useState(false);
  const [loading, setLoading] = useState(false);
  const [isEditing, setIsEditing] = useState(false);

  const getCurrentMetadata = () => {
    setLoading(true);
    getDocumentMetadata(documentId, { include_unbound: true })
      .then((docRes) => {
        const { metadata = {}, fields = [] } = (docRes || {}) as {
          metadata: Record<string, any>;
          fields: MetadataField[];
        };
        const newMetadata: Record<string, any> = {};
        Object.keys(metadata || {}).forEach((key) => {
          const field = fields.find((item) => item.name === key);
          if (field?.type === 'time') {
            newMetadata[key] = metadata[key] ? formatDateTime(metadata[key], 'YYYY-MM-DD HH:mm:ssZZ') : null;
          } else {
            newMetadata[key] = metadata[key];
          }
        });
        setDocumentMetadataFields(fields || []);
        setDocumentMetadata(newMetadata);
      })
      .finally(() => {
        setLoading(false);
      });
  };

  useEffect(() => {
    getCurrentMetadata();
  }, [documentId]);

  const handleStartEdit = () => {
    if (documentMetadataFields.length === 0) return;
    const values: Record<string, any> = {};
    documentMetadataFields.forEach((item) => {
      const rawValue = documentMetadata[item.name];
      if (item.type === 'time') {
        values[item.name] = rawValue ? dayjs(rawValue) : undefined;
      } else {
        values[item.name] = rawValue ?? undefined;
      }
    });
    form.setFieldsValue(values);
    setIsEditing(true);
  };

  const handleCancelEdit = () => {
    setIsEditing(false);
    form.resetFields();
    getCurrentMetadata();
  };

  const handleSave = async () => {
    const values = form.getFieldsValue();
    const metadata: Record<string, any> = {};
    documentMetadataFields.forEach((field) => {
      const value = values[field.name];
      if (field.type === 'time') {
        metadata[field.name] = value && dayjs(value).isValid()
          ? dayjs(value).format('YYYY-MM-DD HH:mm:ssZZ')
          : null;
      } else if (field.type === 'number') {
        metadata[field.name] = value === undefined || value === null || value === '' ? null : value;
      } else {
        metadata[field.name] = value === undefined || value === null || value === '' ? null : value;
      }
    });

    setIsSaving(true);
    try {
      await updateDocumentMetadata(documentId, { metadata });
      message.success(t('common.saveSuccess'));
      setIsEditing(false);
      getCurrentMetadata();
    } catch {
      // Keep edit mode when saving fails.
    } finally {
      setIsSaving(false);
    }
  };

  const renderFieldValue = (field: MetadataField) => {
    if (!isEditing) {
      const value = documentMetadata[field.name];
      const isEmpty = value === undefined || value === null || value === '';
      return (
        <button
          type="button"
          title={t('knowledgeBase.metadata.clickToEditValue')}
          onClick={handleStartEdit}
          className={`rb:block rb:h-8! rb:w-full rb:cursor-pointer rb:rounded-md rb:border rb:border-transparent rb:bg-transparent rb:px-2 rb:py-1 rb:text-left rb:text-[13px] rb:leading-5 rb:hover:bg-gray-100 ${
            isEmpty ? 'rb:text-gray-500' : 'rb:text-[#1D2129]'
          }`}
        >
          {isEmpty ? t('knowledgeBase.metadata.emptyValue') : value}
        </button>
      );
    }

    switch (field.type) {
      case 'number':
        return (
          <InputNumber
            placeholder={t('knowledgeBase.metadata.enterValue')}
            className="rb:w-full!"
          />
        );
      case 'time':
        return (
          <DatePicker
            showTime
            allowClear
            placeholder={t('knowledgeBase.metadata.selectTime')}
            format="YYYY-MM-DD HH:mm:ss"
            className="rb:w-full!"
          />
        );
      default:
        return (
          <Input
            allowClear
            placeholder={t('knowledgeBase.metadata.enterValue')}
          />
        );
    }
  };

  return (
    <div className="rb:mb-4">
      <Flex align="center" justify="space-between" gap={8} className="rb:mb-2.5!">
        <Flex align="center" gap={6}>
          <h3 className="rb:mb-0! rb:text-[14px] rb:font-semibold rb:leading-5 rb:text-[#1D2129]">
            {t('knowledgeBase.metadata.label')}
          </h3>
          <Tooltip title={t('knowledgeBase.metadata.description')}>
            <div className="rb:size-3.5 rb:bg-cover rb:bg-[url('@/assets/images/common/question.svg')] rb:shrink-0"></div>
          </Tooltip>
        </Flex>
        {isEditing ? (
          <Space size={6}>
            <Button size="small" onClick={handleCancelEdit} disabled={isSaving}>
              {t('common.cancel')}
            </Button>
            <Button size="small" type="primary" onClick={handleSave} disabled={isSaving} loading={isSaving}>
              {t('common.save')}
            </Button>
          </Space>
        ) : documentMetadataFields.length > 0 ? (
          <Button
            type="link"
            size="small"
            onClick={handleStartEdit}
          >
            {t('common.edit')}
          </Button>
        ) : null}
      </Flex>

      {loading ? (
        <div className="rb:py-4 rb:text-center rb:text-gray-500">{t('common.loading')}</div>
      ) : documentMetadataFields.length > 0 ? (
        <Form
          form={form}
          layout="horizontal"
          labelAlign="left"
          colon={false}
          labelCol={{ flex: '0 0 116px' }}
          wrapperCol={{ flex: '1 1 0' }}
        >
          <Flex vertical gap={10}>
            {documentMetadataFields.map(field => (
              <Form.Item
                key={field.id || field.name}
                name={isEditing ? field.name : undefined}
                label={(
                  <span
                    title={field.name}
                    className="rb:block rb:w-full rb:truncate rb:font-mono rb:text-[12.5px] rb:leading-[18.75px] rb:text-gray-600"
                  >
                    {field.name}
                  </span>
                )}
                className="rb:mb-0! rb:w-full"
              >
                {renderFieldValue(field)}
              </Form.Item>
            ))}
          </Flex>
        </Form>
      ) : (
        <Empty size={88} />
      )}
    </div>
  );
};

export default DocumentMetadata;
