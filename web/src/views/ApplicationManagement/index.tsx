/**
 * Application Management Page
 * Displays and manages all applications in the workspace
 * Supports creating, editing, and deleting applications
 */

import React, { useState, useRef, useEffect, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, App, Select, Space, Dropdown, type SegmentedProps, Flex, Form, message } from 'antd';
import clsx from 'clsx';
import { useSearchParams } from 'react-router-dom'

import ApplicationModal from './components/ApplicationModal';
import type { Application, ApplicationModalRef, Query, UploadWorkflowModalRef } from './types';
import SearchInput from '@/components/SearchInput'
import { getApplicationListUrl, deleteApplication, deleteSpaceShare } from '@/api/application'
import PageScrollList, { type PageScrollListRef } from '@/components/PageScrollList'
import { formatDateTime } from '@/utils/format';
import UploadWorkflowModal from './components/UploadWorkflowModal'
import UploadModal from './components/UploadModal'
import PageTabs from '@/components/PageTabs'
import MySharing, { type MySharingRef } from './MySharing'
import RbCard from '@/components/RbCard'
import RbButton from '@/components/RbButton'
import RbDescriptions from '@/components/RbDescriptions'
import OverflowTags from '@/components/OverflowTags'
import Tag from '@/components/Tag'
import { types } from './constants'
import PrivateWrap from '@/components/PrivateWrap';
import { AppOntology, GET_DEFAULT_ONTOLOGY_COMPOSITION, OntologyConfigModal, type OntologyConfigModalRef, type DefaultOntologyComposition } from '@redbear/memory-brick';
import { request } from '@/utils/request'
import { isPrivateAvailable } from '@/utils/private'
import { useUser } from '@/store/user';
import { usePermission } from '@/hooks/usePermission';

const tabKeys = ['apps', 'sharing', 'myShare']
/**
 * Application management main component
 */
const ApplicationManagement: React.FC = () => {
  const { t } = useTranslation();
  const { hasAction } = usePermission();
  const { modal } = App.useApp();
  const [searchParams] = useSearchParams()
  const { user, storageType } = useUser()
  const showOntology = storageType === 'neo4j'
  const applicationModalRef = useRef<ApplicationModalRef>(null);
  const scrollListRef = useRef<PageScrollListRef>(null)
  const mySharingRef = useRef<MySharingRef>(null)
  const uploadWorkflowModalRef = useRef<UploadWorkflowModalRef>(null);
  const uploadModalRef = useRef<UploadWorkflowModalRef>(null);
  const [form] = Form.useForm<Query>()
  const query = Form.useWatch([], form)
  const [activeTab, setActiveTab] = useState(() => {
    const pendingTab = localStorage.getItem('pendingAppTab');
    if (pendingTab && tabKeys.includes(pendingTab)) {
      localStorage.removeItem('pendingAppTab');
      return pendingTab;
    }
    return 'apps';
  });

  useEffect(() => {
    // Convert URLSearchParams to a plain object for easier access
    const data = Object.fromEntries(searchParams)
    const { type } = data
    form.setFieldValue('type', type || undefined)
    
    // Check for pending tab from localStorage (set after workspace switch)
    const pendingTab = localStorage.getItem('pendingAppTab');
    if (pendingTab && tabKeys.includes(pendingTab)) {
      localStorage.removeItem('pendingAppTab');
      setActiveTab(pendingTab);
    }
  }, [searchParams])

  /** Refresh application list */
  const refresh = () => {
    scrollListRef.current?.refresh();
  }
  const refreshOntology = () => {
    if (activeTab === 'myShare') {
      mySharingRef.current?.refresh();
    } else {
      refresh();
    }
  }
  
  /** Open create application modal */
  const handleCreate = () => {
    applicationModalRef.current?.handleOpen();
  }
  /** Navigate to application configuration page */
  const handleEdit = (item: Application) => {
    let url = `/#/application/config/${item.id}`
    if (item.is_shared) {
      url += `/${activeTab}`
    }
    window.open(url);
  }
  /** Delete application with confirmation */
  const handleDelete = (item: Application) => {
    modal.confirm({
      title: t('common.confirmDeleteDesc', { name: item.name }),
      okText: t('common.delete'),
      cancelText: t('common.cancel'),
      okType: 'danger',
      onOk: () => {
        const request = activeTab === 'sharing'
          ? deleteSpaceShare(item.id)
          : deleteApplication(item.id)
      request
        .then(() => {
          message.success(t('common.deleteSuccess'))
          refresh();
        })
        .catch(() => {
          console.error('Failed to delete application');
        });
      }
    })
  }

  const handleImport = () => {
    uploadWorkflowModalRef.current?.handleOpen()
  }
  const handleClick = ({ key }: { key: string }) => {
    switch (key) {
      case 'thirdParty':
        handleImport()
        break;
      case 'import':
        uploadModalRef.current?.handleOpen()
    }
  }
  const formatTabItems = useMemo(() => {
    return tabKeys.map(value => ({
      value,
      label: t(`application.${value}`),
    }))
  }, [tabKeys, t])
  /** Handle tab change */
  const handleChangeTab = (value: SegmentedProps['value']) => {
    setActiveTab(value as string);
    form.resetFields()
  }
  const [focus, setFocus] = useState(false)

  const formatQuery = () => {
    const { search_type = 'search', search, ...rest } = query || {}
    return {
      ...rest,
      shared_only: activeTab === 'sharing',
      include_shared: activeTab !== 'apps',
      // include_shared: true,
      [search_type || 'search']: search
    } as Query
  }

  const [defaultOntology, setDefaultOntology] = useState<DefaultOntologyComposition>({} as DefaultOntologyComposition)
  const ontologyConfigModalRef = useRef<OntologyConfigModalRef>(null)
  const getDefaultOntology = () => {
    console.log('GET_DEFAULT_ONTOLOGY_COMPOSITION', GET_DEFAULT_ONTOLOGY_COMPOSITION)
    if (typeof GET_DEFAULT_ONTOLOGY_COMPOSITION !== 'string') return;
    request.get(GET_DEFAULT_ONTOLOGY_COMPOSITION)
      .then((res) => {
        setDefaultOntology(res as DefaultOntologyComposition)
      })
  }

  useEffect(() => {
    if (isPrivateAvailable && showOntology) {
      getDefaultOntology()
    }
  }, [showOntology])
  return (
    <Flex vertical gap={16} className="rb:h-full">
      <Flex justify="space-between">
        <PageTabs
          value={activeTab}
          options={formatTabItems}
          onChange={handleChangeTab}
        />

        <Form
          form={form}
          initialValues={{
            search_type: 'search'
          }}
        >
          {activeTab !== 'myShare' &&
            <Space size={8}>
              <Form.Item name="type" noStyle>
                <Select
                  placeholder={t('application.applicationTypePlaceholder')}
                  options={(activeTab === 'sharing' ? types.filter(type => type !== 'multi_agent') : types).map((type) => ({
                    value: type,
                    label: t(`application.${type}`),
                  }))}
                  allowClear
                  variant="filled"
                  className="rb:w-30!"
                  popupMatchSelectWidth={false}
                />
              </Form.Item>
              {showOntology &&
                <PrivateWrap>
                  {() => (
                    <Form.Item name="ontology_status" noStyle>
                      <Select
                        placeholder={t('application.ontologyStatusPlaceholder')}
                        options={['bound', 'default'].map(status => ({
                          value: status,
                          label: t(`application.ontology_${status}`)
                        }))}
                        allowClear
                        variant="filled"
                        className="rb:w-30!"
                        popupMatchSelectWidth={false}
                      />
                    </Form.Item>
                  )}
                </PrivateWrap>
              }
              
              <Flex
                className={clsx("rb-border rb:rounded-lg rb:bg-[#FFFFFF]", {
                  'rb:border-primary-600!': focus
                })}
                onMouseEnter={() => setFocus(true)}
                onMouseLeave={() => setFocus(false)}
              >
                <Form.Item name="search_type" noStyle>
                  <Select
                    options={[
                      { value: 'search', label: t('application.name') },
                      { value: 'tag_search', label: t('application.tags') },
                    ]}
                    variant="borderless"
                    className="rb:w-20!"
                    onFocus={() => setFocus(true)}
                    onBlur={() => setFocus(false)}
                  />
                </Form.Item>
                <Form.Item name="search" noStyle>
                  <SearchInput
                    hasPrefix={false}
                    placeholder={t('application.searchPlaceholder')}
                    className="rb:w-55!"
                    variant="borderless"
                    onFocus={() => setFocus(true)}
                    onBlur={() => setFocus(false)}
                  />
                </Form.Item>
              </Flex>
              {activeTab === 'apps' &&
                <Space size={10}>
                  {hasAction('business.application:import_app') && (
                    <Dropdown
                      menu={{
                        items: [
                          { key: 'thirdParty', label: t('application.importWorkflow') },
                          { key: 'import', label: t('application.import') },
                        ], onClick: handleClick
                      }}
                      placement="bottomRight"
                    >
                      <Button>
                        {t('application.import')}
                      </Button>
                    </Dropdown>
                  )}
                  {hasAction('business.application:create_app') && (
                    <RbButton type="primary" icon={<div className="rb:size-3 rb:bg-cover rb:bg-[url('@/assets/images/common/plus.svg')]"></div>} onClick={handleCreate}>
                      {t('application.createApplication')}
                    </RbButton>
                  )}
                </Space>
              }
            </Space>
          }
        </Form>
      </Flex>

      {(activeTab === 'apps' || activeTab === 'sharing') &&
        <PageScrollList<Application, Query>
          key={activeTab}
          ref={scrollListRef}
          url={getApplicationListUrl}
          needLoading={false}
          column={3}
          query={formatQuery()}
          heightClass="rb:flex-1!"
          renderItem={(item) => (
            <RbCard
              title={item.name}
              avatarText={item.name.trim()[0]}
              avatarClassName={clsx({
                'rb:bg-[#155EEF]': item.type === 'agent',
                'rb:bg-[#9C6FFF]!': item.type === 'multi_agent',
                'rb:bg-primary-600': item.type.includes('workflow'),
              })}
              footer={
                item.is_shared
                  ? hasAction('business.application:unshare')
                    ? <div className="rb:grid rb:grid-cols-2 rb:gap-3">
                      <RbButton block onClick={() => handleEdit(item)}>{t('common.view')}</RbButton>
                      <RbButton danger block onClick={() => handleDelete(item)}>{t('common.remove')}</RbButton>
                    </div>
                    : <RbButton block onClick={() => handleEdit(item)}>{t('common.view')}</RbButton>
                  : hasAction('business.application:delete')
                    ? <div className="rb:grid rb:grid-cols-2 rb:gap-3">
                      <RbButton danger block onClick={() => handleDelete(item)}>{t('common.delete')}</RbButton>
                      <RbButton type="primary" ghost block onClick={() => handleEdit(item)}>{t('application.configuration')}</RbButton>
                    </div>
                    : <RbButton type="primary" ghost block onClick={() => handleEdit(item)}>{t('application.configuration')}</RbButton>
              }
            >
              <RbDescriptions
                items={['type', 'source', 'tags', 'created_at'].map(key => ({
                  key,
                  label: t(`application.${key}`),
                  children: <span className={clsx('rb:font-medium', {
                    'rb:text-blue-500': key === 'type',
                  })}>
                    {key === 'source' && item.is_shared
                      ? item.source_workspace_name
                      : key === 'source' && !item.is_shared
                        ? item.source === 'local' ? t('application.configuration') : t(`application.${item.source}`)
                        : key === 'created_at'
                          ? formatDateTime(item.created_at, 'YYYY-MM-DD HH:mm:ss')
                          : key === 'tags'
                            ? <OverflowTags
                              items={item.tags.map(tag => <Tag>{tag}</Tag>)}
                            />
                            : t(`application.${item[key as keyof Application]}`)
                    }
                  </span>
                }))}
              />

              {showOntology && item.ontology &&
                <PrivateWrap>
                  {() => <AppOntology app={item} className="rb:mt-3!" onClick={(item) => ontologyConfigModalRef.current?.open(item)} />}
                </PrivateWrap>
              }
            </RbCard>
          )}
        />
      }
      {activeTab === 'myShare' && <MySharing ref={mySharingRef} switchOntology={(item) => ontologyConfigModalRef.current?.open(item)} />}
      

      <ApplicationModal
        ref={applicationModalRef}
        refresh={refresh}
      />

      <UploadWorkflowModal
        ref={uploadWorkflowModalRef}
        refresh={refresh}
      />
      <UploadModal
        ref={uploadModalRef}
        refresh={refresh}
      />
      {showOntology &&
        <PrivateWrap>
          {() => (
            <OntologyConfigModal
              ref={ontologyConfigModalRef}
              request={request}
              defaultOntology={defaultOntology}
              refresh={refreshOntology}
              isSuperuser={user?.is_superuser}
            />
          )}
        </PrivateWrap>
      }
    </Flex>
  );
};

export default ApplicationManagement