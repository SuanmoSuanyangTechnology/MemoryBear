/**
 * Model Management Main Page
 * Manages AI models with three views: group models, model list, and model square
 * Supports filtering, searching, and CRUD operations
 */

import { useEffect, useState, useRef, type FC } from 'react';
import { Button, Flex, Space, type SegmentedProps, Form } from 'antd'
import { useTranslation } from 'react-i18next';

import GroupModelModal from './components/GroupModelModal'
import type { ModelListItem, GroupModelModalRef, CustomModelModalRef, BaseRef, Query } from './types'
import SearchInput from '@/components/SearchInput'
import PageTabs from '@/components/PageTabs'
import GroupModel from './Group'
import ModelList from './List'
import ModelSquare from './Square'
import CustomModelModal from './components/CustomModelModal'
import CustomSelect from '@/components/CustomSelect'
import { modelTypeUrl, modelProviderUrl } from '@/api/models'
import { formatModelType } from './utils'
import { usePermission } from '@/hooks/usePermission'
import PageEmpty from '@/components/Empty/PageEmpty'

/**
 * Available tab keys
 */
const tabKeys = ['square', 'list', 'group']

/** Tab key → tab permission code */
const tabPermissionCode: Record<string, string> = {
  square: 'tenant.models:model_plaza',
  list: 'tenant.models:model_list',
  group: 'tenant.models:composite',
}

/**
 * Model management main component
 */const ModelManagement: FC = () => {
  const { t } = useTranslation();
  const { hasAction, hasTab } = usePermission();
  const [activeTab, setActiveTab] = useState('square');
  const configModalRef = useRef<GroupModelModalRef>(null)
  const customModelModalRef = useRef<CustomModelModalRef>(null)
  const groupRef = useRef<BaseRef>(null)
  const modelListRef = useRef<BaseRef>(null)
  const [form] = Form.useForm<Query>()
  const query = Form.useWatch([], form)

  /** Tabs the current user has permission for */
  const availableTabKeys = tabKeys.filter((value) => !tabPermissionCode[value] || hasTab(tabPermissionCode[value]));

  /** When the default tab lacks permission, switch to the first permitted tab */
  useEffect(() => {
    if (availableTabKeys.length > 0 && !availableTabKeys.includes(activeTab)) {
      setActiveTab(availableTabKeys[0]);
    }
  }, [availableTabKeys.join(','), activeTab]);

  /** Format tab items with translations */
  const formatTabItems = () => {
    return availableTabKeys.map(value => ({
      value,
      label: t(`modelNew.${value}`),
    }))
  }
  /** Handle tab change */
  const handleChangeTab = (value: SegmentedProps['value']) => {
    setActiveTab(value as string);
    form.resetFields()
  }

  /** Open edit modal based on active tab */
  const handleEdit = (vo?: ModelListItem | ModelListItem) => {
    switch(activeTab) {
      case 'group':
        configModalRef?.current?.handleOpen(vo as ModelListItem)
        break
      case 'list':
        customModelModalRef?.current?.handleOpen(vo as ModelListItem)
        break
    }
  }
  /** Refresh list based on active tab */
  const handleRefresh = (isEdit?: boolean) => {
    switch (activeTab) {
      case 'group':
        groupRef.current?.getList()
        break
      case 'list':
        if (isEdit) {
          modelListRef.current?.modelListDetailRefresh?.()
        } else {
          modelListRef.current?.getList()
        }
        break
    }
  }

  return (
    <>
      <Flex justify="space-between" align="center" className="rb:mb-3!">
        <PageTabs
          value={activeTab}
          options={formatTabItems()}
          onChange={handleChangeTab}
        />

        <Form form={form}>
          <Space size={12}>
            {activeTab === 'list' &&
              <Form.Item name="type" noStyle>
                <CustomSelect
                  url={modelTypeUrl}
                  hasAll={false}
                  format={(items) => items.map((item) => ({ label: formatModelType(item), value: String(item) }))}
                  className="rb:w-40"
                  allowClear={true}
                  placeholder={t('modelNew.type')}
                />
              </Form.Item>
            }
            {activeTab === 'list' &&
              <Form.Item name="provider" noStyle>
                <CustomSelect
                  url={modelProviderUrl}
                  hasAll={false}
                  format={(items) => items.map((item) => ({ label: String(item.provider).charAt(0).toUpperCase() + String(item.provider).slice(1), value: String(item.provider) }))}
                  className="rb:w-40"
                  allowClear={true}
                  placeholder={t('modelNew.provider')}
                />
              </Form.Item>
            }
            {activeTab !== 'list' &&
              <Form.Item name="search" noStyle>
                <SearchInput
                  maxLength={50}
                  placeholder={t(`modelNew.${activeTab}SearchPlaceholder`)}
                />
              </Form.Item>
            }
            {activeTab === 'group' && hasAction('tenant.models:composite:create_composite') && <Button type="primary" onClick={() => handleEdit()}>+ {t('modelNew.createGroupModel')}</Button>}
            {activeTab === 'list' && hasAction('tenant.models:model_list:custom_model') && <Button type="primary" onClick={() => handleEdit()}>+ {t('modelNew.createCustomModel')}</Button>}
          </Space>
        </Form>
      </Flex>

      <div className="rb:w-full rb:h-[calc(100%-44px)] rb:overflow-y-auto">
        {availableTabKeys.length > 0 ? (
          <>
            {activeTab === 'group' && <GroupModel ref={groupRef} query={query} handleEdit={handleEdit} />}
            {activeTab === 'list' && <ModelList ref={modelListRef} query={query} handleEdit={handleEdit} handleCloseModel={() => customModelModalRef.current?.handleClose() } />}
            {activeTab === 'square' && <ModelSquare query={query} />}
          </>
        ) : (
          <PageEmpty />
        )}
      </div>
      <GroupModelModal
        ref={configModalRef}
        refresh={handleRefresh}
      />
      <CustomModelModal
        ref={customModelModalRef}
        refresh={handleRefresh}
      />
    </>
  )
}

export default ModelManagement