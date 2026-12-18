import React, { useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, App, Flex, Space } from 'antd';
import { ExportOutlined } from '@ant-design/icons';
import clsx from 'clsx';
import copy from 'copy-to-clipboard'

import type { ApiKey, ApiKeyModalRef } from './types';
import { usePermission } from '@/hooks/usePermission';
import ApiKeyModal from './components/ApiKeyModal';
import ApiKeyDetailModal from './components/ApiKeyDetailModal';
import RbCard from '@/components/RbCard'
import MoreDropdown from '@/components/MoreDropdown'
import useDeleteConfirm from '@/hooks/useDeleteConfirm'
import { getApiKeyListUrl, deleteApiKey } from '@/api/apiKey';
import PageScrollList, { type PageScrollListRef } from '@/components/PageScrollList'
import { formatDateTime } from '@/utils/format';
import Tag from '@/components/Tag'
import { maskApiKeys } from '@/utils/apiKeyReplacer';
import RbDescriptions from '@/components/RbDescriptions';
import { openHelpCenter } from '@/utils/help';

/**
 * API Key Management page component
 * Manages service API keys with CRUD operations
 */
const ApiKeyManagement: React.FC = () => {
  // Hooks
  const { t, i18n } = useTranslation();
  const { message } = App.useApp();
  const deleteConfirm = useDeleteConfirm();
  const { hasAction } = usePermission();
  
  // Refs
  const apiKeyModalRef = useRef<ApiKeyModalRef>(null);
  const apiKeyDetailModalRef = useRef<ApiKeyModalRef>(null)
  const scrollListRef = useRef<PageScrollListRef>(null)

  /**
   * Refresh the API key list
   */
  const refresh = () => {
    scrollListRef.current?.refresh();
  }
  
  /**
   * Open modal to create or edit API key
   * @param item - Optional API key item for edit mode
   */
  const handleEdit = (item?: ApiKey) => {
    apiKeyModalRef.current?.handleOpen(item);
  }
  
  /**
   * Open modal to view API key details
   * @param item - API key item to view
   */
  const handleView = (item: ApiKey) => {
    apiKeyDetailModalRef.current?.handleOpen(item);
  }
  
  /**
   * Delete API key with confirmation
   * @param item - API key item to delete
   */
  const handleDelete = (item: ApiKey) => {
    deleteConfirm({
      name: item.name,
      onOk: () => deleteApiKey(item.id).then(refresh),
    })
  }
  /**
   * Copy content to clipboard
   * @param content - Content to copy
   */
  const handleCopy = (content: string) => {
    copy(content)
    message.success(t('common.copySuccess'))
  }
  const handleGotoEndpointConfig = () => {
    openHelpCenter(i18n.language as 'zh' | 'en', 'api-key')
  }
  return (
    <Flex vertical gap={16} className="rb:h-full!">
      <Flex justify="flex-end">
        <Space>
          <Button onClick={() => handleGotoEndpointConfig()}>
            {t('apiKey.endpointConfig')}
            <ExportOutlined />
          </Button>
          {hasAction('tenant.settings_keys:api_key_create') && (
            <Button type="primary" onClick={() => handleEdit()}>
              {t('apiKey.createApiKey')}
            </Button>
          )}
        </Space>
      </Flex>

      <PageScrollList<ApiKey, { is_active: boolean; type: string }>
        ref={scrollListRef}
        url={getApiKeyListUrl}
        query={{ is_active: true, type: 'service' }}
        column={3}
        heightClass="rb:flex-1!"
        renderItem={(apiKeyItem) => {
          return (
            <RbCard
              title={apiKeyItem.name}
              extra={<MoreDropdown
                items={[
                  ...(hasAction('tenant.settings_keys:api_key_update') ? [{
                    key: 'edit',
                    icon: <div className="rb:size-4 rb:bg-cover rb:cursor-pointer rb:bg-[url('@/assets/images/common/edit_bold.svg')]" />,
                    label: t('common.edit'),
                    onClick: () => handleEdit(apiKeyItem),
                  }] : []),
                  {
                    key: 'view',
                    icon: <div className="rb:size-4 rb:bg-cover rb:cursor-pointer rb:bg-[url('@/assets/images/common/eye.svg')]" />,
                    label: t('common.view'),
                    onClick: () => handleView(apiKeyItem),
                  },
                  ...(hasAction('tenant.settings_keys:api_key_delete') ? [{
                    key: 'delete',
                    danger: true,
                    icon: <div className="rb:size-4 rb:bg-cover rb:cursor-pointer rb:bg-[url('@/assets/images/common/delete_red_big.svg')]" />,
                    label: t('common.delete'),
                    onClick: () => handleDelete(apiKeyItem),
                  }] : []),
                ]}
              />}
              variant="borderless"
              headerClassName="rb:min-h-[42px]!"
              titleClassName="rb:line-clamp-1!"
            >
              <Flex gap={6} className="rb:-mt-2! rb:mb-4! rb:flex-wrap!">
                {apiKeyItem.scopes?.includes('memory') && <Tag>{t('apiKey.memoryEngine')}</Tag>}
                {apiKeyItem.scopes?.includes('rag') && <Tag color="success">{t('apiKey.knowledgeBase')}</Tag>}
                {apiKeyItem.scopes?.includes('app_mgmt') && <Tag>{t('apiKey.app_mgmt')}</Tag>}
                {apiKeyItem.scopes?.includes('asset') && <Tag color="success">{t('apiKey.asset')}</Tag>}
                {!apiKeyItem.scopes?.some(scope => ['memory', 'rag', 'app_mgmt', 'asset'].includes(scope)) && <div className="rb:font-regular! rb:text-gray-600">{t('apiKey.noScopes')}</div>}
              </Flex>
              <RbDescriptions
                items={['id', 'is_expired', 'created_at'].map(key => ({
                  key,
                  label: t(`apiKey.${key}`),
                  children: <span className={clsx({
                    'rb:font-medium': key === 'id',
                  })}>
                    {key === 'created_at'
                      ? formatDateTime(apiKeyItem[key], 'YYYY-MM-DD HH:mm:ss')
                      : key === 'is_expired'
                        ? <Tag color={apiKeyItem[key] ? 'error' : 'processing'}>{apiKeyItem[key] ? t('apiKey.inactive') : t('apiKey.active')}</Tag>
                        : String(apiKeyItem[key as keyof ApiKey])
                    }
                  </span>
                }))}
                classNames={{
                  label: 'rb:w-20!'
                }}
              />

              <Flex align="center" justify="space-between" className="rb:h-8! rb:mt-4! rb:py-1! rb:pl-2.5! rb:pr-1! rb:bg-gray-100 rb:rounded-md rb:leading-5">
                {maskApiKeys(apiKeyItem.api_key)}
                
                {hasAction('tenant.settings_keys:api_key_copy') && <div onClick={() => handleCopy(apiKeyItem.api_key)} className="rb:cursor-pointer rb:rounded-md rb:size-6 rb:bg-[url('@/assets/images/common/copy_dark.svg')] rb:bg-size-[16px_16px] rb:bg-center rb:bg-no-repeat rb:hover:bg-[rgba(0,0,0,0.08)]"></div>}
              </Flex>
            </RbCard>
          );
        }}
      />

      <ApiKeyModal
        ref={apiKeyModalRef}
        refresh={refresh}
      />
      <ApiKeyDetailModal
        ref={apiKeyDetailModalRef}
        handleCopy={handleCopy}
      />
    </Flex>
  );
};

export default ApiKeyManagement;