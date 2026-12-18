/*
 * @Author: ZhaoYing 
 * @Date: 2026-03-24 15:41:20 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-09-02 17:55:40
 */
import { type FC, useRef, useState, useMemo, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { useParams } from 'react-router-dom';
import dayjs from 'dayjs';
import { Flex, Button, Form, Switch, Space, Divider, App, Dropdown, DatePicker, type SegmentedProps } from 'antd';
import type { ColumnsType } from 'antd/es/table';

import { getAppLogsUrl, getPureWorkflowAppLogsUrl, getAnnotationsListUrl, getAnnotationsSettings, updateAnnotationsSettings, deleteAnnotations, deleteAllAnnotations, exportAnnotation, } from '@/api/application';
import Table, { type TableRef } from '@/components/Table'
import { formatDateTime } from '@/utils/format';
import type { LogItem, LogDetailModalRef, AnnotationItem, AnnotationSettingForm, AnnotationSettingModalRef, AnnotationFormModalRef, HitHistoryDetailRef } from './types'
import LogDetailModal from './components/LogDetailModal'
import AnnotationsSettingsModal from './components/AnnotationsSettingsModal'
import AnnotationFormModal from './components/AnnotationFormModal'
import BatchImportModal from './components/BatchImportModal'
import SearchInput from '@/components/SearchInput'
import type { Application } from '@/views/ApplicationManagement/types'
import PageTabs from '@/components/PageTabs'
import HitHistoryDetail from './components/HitHistoryDetail'
import { usePermission } from '@/hooks/usePermission'

const { RangePicker } = DatePicker;

const tabKeys = ['logs', 'annotations']
const Logs: FC<{ application: Application; }> = ({ application }) => {
  const { t } = useTranslation();
  const { hasAction } = usePermission();
  const { id, source } = useParams();
  const { message, modal } = App.useApp();
  const logDetailRef = useRef<LogDetailModalRef>(null);
  const batchImportRef = useRef<{ handleOpen: () => void; handleClose: () => void }>(null);
  const [form] = Form.useForm();
  const values = Form.useWatch([], form);

  const handleViewDetail = (item: LogItem) => {
    logDetailRef.current?.handleOpen(item);
  }

  /** Table column configuration */
  const columns: ColumnsType<LogItem> = [
    {
      title: t('application.logTitle'),
      dataIndex: 'title',
      key: 'title',
      width: 500,
      className: 'rb:text-[#212332]',
    },
    {
      title: 'User ID',
      dataIndex: 'user_id',
      key: 'user_id',
      width: 360,
    },
    {
      title: t('application.created_at'),
      dataIndex: 'created_at',
      key: 'created_at',
      width: 180,
      render: (createdAt: string) => formatDateTime(createdAt, 'YYYY-MM-DD HH:mm:ss'),
    },
    {
      title: t('common.updated_at'),
      dataIndex: 'updated_at',
      key: 'updated_at',
      width: 180,
      render: (updatedAt: string) => updatedAt ? formatDateTime(updatedAt, 'YYYY-MM-DD HH:mm:ss') : '-',
    },
    {
      title: t('common.operation'),
      key: 'action',
      fixed: 'right',
      width: 80,
      render: (_, record) => (
        <Flex wrap>
          <Button
            type="link"
            onClick={() => handleViewDetail(record as LogItem)}
          >
            {t('common.view')}
          </Button>
        </Flex>
      ),
    },
  ];
  const pureWorkflowColumns: ColumnsType<LogItem> = [
    {
      title: t('application.execution_id'),
      dataIndex: 'execution_id',
      key: 'execution_id',
      className: 'rb:text-[#212332]',
    },
    {
      title: t('application.created_at'),
      dataIndex: 'created_at',
      key: 'created_at',
      render: (createdAt: string) => formatDateTime(createdAt, 'YYYY-MM-DD HH:mm:ss'),
    },
    {
      title: t('common.operation'),
      key: 'action',
      fixed: 'right',
      render: (_, record) => (
        <Flex wrap>
          <Button
            type="link"
            onClick={() => handleViewDetail(record as LogItem)}
          >
            {t('common.view')}
          </Button>
        </Flex>
      ),
    },
  ];
  const [activeTab, setActiveTab] = useState('logs');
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

  const [annotationsSettings, setAnnotationsSettings] = useState<AnnotationSettingForm | null>(null);
  const annotationsTableRef = useRef<TableRef>(null);
  const annotationsSettingsRef = useRef<AnnotationSettingModalRef>(null);
  const annotationFormRef = useRef<AnnotationFormModalRef>(null);
  const hitHistoryDetailRef = useRef<HitHistoryDetailRef>(null);
  
  useEffect(() => {
    if (activeTab === 'annotations') {
      getSetting()
    }
  }, [activeTab])
  const getSetting = () => {
    getAnnotationsSettings(id as string).then(res => {
      setAnnotationsSettings(res as AnnotationSettingForm | null)
    })
  }
  const updateSetting = () => {
    updateAnnotationsSettings(id as string, { enabled: 0 })
      .then(() => {
        message.success(t('common.operateSuccess'))
        getSetting()
      })
  }
  const refreshAnnotations = () => {
    annotationsTableRef.current?.loadData()
  }
  const handleDelete = (vo: AnnotationItem) => {
    if (!id) return
    modal.confirm({
      title: t('common.confirmDeleteDesc', { name: vo.question }),
      okText: t('common.delete'),
      cancelText: t('common.cancel'),
      okType: 'danger',
      onOk: () => {
        deleteAnnotations(id, vo.id)
          .then(() => {
            refreshAnnotations();
            message.success(t('common.deleteSuccess'))
          })
      }
    })
  }
  const handleDeleteAll = () => {
    if (!id) return
    modal.confirm({
      title: t('application.confirmDeleteAllAnnotation'),
      okText: t('common.delete'),
      cancelText: t('common.cancel'),
      okType: 'danger',
      onOk: () => {
        deleteAllAnnotations(id)
          .then(() => {
            refreshAnnotations();
            message.success(t('common.deleteSuccess'))
          })
      }
    })
  }
  const handleExport = (type: 'csv' | 'json') => {
    if (!id) return
    exportAnnotation(id, type)
  }
  const annotationsColumns: ColumnsType<AnnotationItem> = [
    {
      title: t('application.question'),
      dataIndex: 'question',
      key: 'question',
    },
    {
      title: t('application.answer'),
      dataIndex: 'answer',
      key: 'answer',
      minWidth: 200,
    },
    {
      title: t('application.hit_count'),
      dataIndex: 'hit_count',
      key: 'hit_count',
      width: 100,
      render: (hitCount: number) => hitCount,
    },
    {
      title: t('application.created_at'),
      dataIndex: 'created_at',
      key: 'created_at',
      width: 180,
      render: (createdAt: string) => formatDateTime(createdAt, 'YYYY-MM-DD HH:mm:ss'),
    },
    {
      title: t('common.operation'),
      key: 'action',
      width: 200,
      render: (_, record) => (
        <Space size="large">
          <Button
            type="link"
            onClick={() => hitHistoryDetailRef.current?.handleOpen(id as string, record.id)}
          >
            {t('application.hitHistory')}
          </Button>
          {hasAction('business.application:log_annotation:annotation_update') && (
            <Button
              type="link"
              onClick={() => annotationFormRef.current?.handleOpen(record)}
            >
              {t('common.edit')}
            </Button>
          )}
          {hasAction('business.application:log_annotation:annotation_delete') && (
            <Button
              type="link"
              danger={true}
              onClick={() => handleDelete(record)}
            >
              {t('common.delete')}
            </Button>
          )}
        </Space>
      ),
    },
  ]
  const isHideAnnotations = useMemo(() => {
    return ['pure_workflow'].includes(application?.type as string) || source === 'sharing'
  }, [source, application.type])

  const logsQuery = useMemo(() => {
    const { dateRange, ...reset } = values || {}
    if (dateRange && dateRange.length > 0) {
      reset.start_date = dateRange?.[0]?.startOf('d').toISOString()
      reset.end_date = dateRange?.[1]?.endOf('d').toISOString()
    }
    return {
      is_draft: false,
      ...reset,
    }
  }, [values])

  const annotationsQuery = useMemo(() => {
    const rest = { ...(values || {}) }
    delete rest.dateRange
    return rest
  }, [values])

  const isPureWorkflow = useMemo(() => {
    return application?.type === 'pure_workflow'
  }, [application.type])

  return (
    <Flex vertical className="rb:bg-white rb:rounded-lg rb:pt-3! rb:px-3! rb:h-full! rb:overflow-hidden!">
      <Flex justify={!isHideAnnotations ? "space-between" : 'flex-end'} className="rb:mb-3!">
        {!isHideAnnotations &&
          <PageTabs
            value={activeTab}
            options={formatTabItems}
            onChange={handleChangeTab}
          />
        }
        <Form
          form={form}
          initialValues={{
            dateRange: [dayjs().subtract(6, 'day').startOf('day'), dayjs().endOf('day')],
          }}
        >
          <Space size={8}>
            {activeTab === 'logs' &&
              <>
                {!isPureWorkflow &&
                  <Form.Item name="keyword" noStyle>
                    <SearchInput
                      placeholder={t(`application.${activeTab}SearchPlaceholder`)}
                      variant="outlined"
                    />
                  </Form.Item>
                }
                <Form.Item name="dateRange" noStyle>
                  <RangePicker
                    className="rb:w-70"
                    allowClear={false}
                  />
                </Form.Item>
              </>
            }
            {activeTab === 'annotations' && <>
              <Form.Item name="search" noStyle>
                <SearchInput
                  placeholder={t(`application.${activeTab}SearchPlaceholder`)}
                  variant="outlined"
                />
              </Form.Item>

              <Flex align="center" gap={4} className="rb:px-3.75! rb-border rb:h-8 rb:rounded-lg">
                {t('application.annotationsQA')}
                <Switch 
                  value={annotationsSettings?.enabled === 1} disabled={!hasAction('business.application:log_annotation:annotation_settings')} 
                  onChange={(checked) => {
                    if (checked) {
                      // Show settings modal when enabling
                      annotationsSettingsRef.current?.handleOpen();
                    } else {
                      updateSetting()
                    }
                  }}
                />
                {annotationsSettings?.enabled === 1 && hasAction('business.application:log_annotation:annotation_settings') && <>
                  <Divider type="vertical" />
                  <div
                    className="rb:cursor-pointer rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/application/set.svg')]"
                    onClick={() => annotationsSettingsRef.current?.handleOpen()}
                  ></div>
                </>}
              </Flex>
              {hasAction('business.application:log_annotation:annotation_create') && (
                <Button type="primary" onClick={() => annotationFormRef.current?.handleOpen()}>
                  + {t('application.addAnnotations')}
                </Button>
              )}
              {(hasAction('business.application:log_annotation:annotation_import') || hasAction('business.application:log_annotation:annotation_export') || hasAction('business.application:log_annotation:annotation_delete')) && (
                <Dropdown
                  menu={{ items: [
                    ...(hasAction('business.application:log_annotation:annotation_import') ? [{
                      key: 'batchImport',
                      icon: <div className="rb:size-4 rb:bg-cover rb:cursor-pointer rb:bg-[url('@/assets/images/application/import.svg')]" />,
                      label: t('application.batchImport'),
                      onClick: () => batchImportRef.current?.handleOpen(),
                    }] : []),
                    ...(hasAction('business.application:log_annotation:annotation_export') ? [{
                      key: 'batchExport',
                      icon: <div className="rb:size-4 rb:bg-cover rb:cursor-pointer rb:bg-[url('@/assets/images/application/export.svg')]" />,
                      label: t('application.batchExport'),
                      children: [
                        {
                          key: 'CSV',
                          label: 'CSV',
                          onClick: () => handleExport('csv'),
                        },
                        {
                          key: 'JSON',
                          label: 'JSON',
                          onClick: () => handleExport('json'),
                        },
                      ]
                    }] : []),
                    ...(hasAction('business.application:log_annotation:annotation_delete') ? [{
                      key: 'delete',
                      danger: true,
                      icon: <div className="rb:size-4 rb:bg-cover rb:cursor-pointer rb:bg-[url('@/assets/images/common/delete_red_big.svg')]" />,
                      label: t('application.deleteAllAnnotation'),
                      onClick: handleDeleteAll,
                    }] : []),
                  ] }}
                >
                  <Button
                    icon={<div
                      className="rb:cursor-pointer rb:size-5.5 rb:bg-[url('@/assets/images/common/more.svg')] rb:hover:bg-[url('@/assets/images/common/more_hover.svg')]"
                    />}
                  ></Button>
                </Dropdown>
              )}
            </>}
          </Space>
        </Form>
      </Flex>
      <div className="rb:flex-1">
        {activeTab === 'logs' && id && application?.type && <>
          <Table<LogItem>
            apiUrl={isPureWorkflow ? getPureWorkflowAppLogsUrl(id) : getAppLogsUrl(id)}
            apiParams={logsQuery}
            columns={isPureWorkflow ? pureWorkflowColumns : columns}
            rowKey={isPureWorkflow ? 'execution_id' : "id"}
            isScroll={true}
            fillHeight={true}
          />
          <LogDetailModal ref={logDetailRef} source={application?.type} appType={application?.type} />
        </>}
        {!isHideAnnotations && activeTab === 'annotations' && <>
          <Table<AnnotationItem>
            ref={annotationsTableRef}
            apiUrl={getAnnotationsListUrl(id || '')}
            apiParams={annotationsQuery}
            columns={annotationsColumns}
            rowKey="id"
            isScroll={true}
            fillHeight={true}
          />
          <AnnotationsSettingsModal
            ref={annotationsSettingsRef}
            refresh={getSetting}
          />
          <AnnotationFormModal
            ref={annotationFormRef}
            refresh={refreshAnnotations}
          />
          <BatchImportModal
            ref={batchImportRef}
            refresh={refreshAnnotations}
          />
          <HitHistoryDetail
            ref={hitHistoryDetailRef}
          />
        </>}
      </div>
    </Flex>
  );
}
export default Logs;