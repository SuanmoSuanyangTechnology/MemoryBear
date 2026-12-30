/**
 * User Memory Page
 * Displays list of end users with their memory statistics and configuration
 */

import { useRef, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom'
import { Row, Col, Form, Flex, Tooltip, App, Select, Button, type SegmentedProps, type MenuProps } from 'antd';
import { SortAscendingOutlined, SortDescendingOutlined } from '@ant-design/icons';
import copy from 'copy-to-clipboard'

import type { Data, Query, MemoryType, SortField, SortOrder } from './types'
import { userMemoryListUrl } from '@/api/memory';
import { useUser } from '@/store/user'
import RbCard from '@/components/RbCard/Card'
import SearchInput from '@/components/SearchInput';
import RbStatistic from '@/components/RbStatistic';
import MoreDropdown from '@/components/MoreDropdown'
import PageScrollList, { type PageScrollListRef } from '@/components/PageScrollList'
import DeleteConfirmModal, { type DeleteConfirmModalRef } from './components/DeleteConfirmModal';
import MemorySubjectDetailModal, { type MemorySubjectDetailModalRef } from './components/MemorySubjectDetailModal';
import Tag from '@/components/Tag'
import { formatQuotaStatus, StatusProgress } from './components/StatusProgress'
import OverflowTags from '@/components/OverflowTags'
import PageTabs from '@/components/PageTabs';
import { formatDateTime } from '@/utils/format'
import EmbeddingAlert from '@/views/SpaceConfig/components/EmbeddingAlert';
import { usePermission } from '@/hooks/usePermission';

const SORT_DEFAULT_ORDER: Record<SortField, SortOrder> = {
  default: 'asc',
  total: 'desc',
  usage: 'desc',
  name: 'asc',
};

/** Resolve the default sort direction for a field */
const getDefaultSortOrder = (field: SortField): SortOrder => SORT_DEFAULT_ORDER[field];

export default function UserMemory() {
  const { t } = useTranslation();
  const navigate = useNavigate()
  const { storageType } = useUser()
  const isNeo4j = storageType === 'neo4j'
  const { message } = App.useApp()
  const { hasAction } = usePermission();

  const [form] = Form.useForm()
  const keyword = Form.useWatch(['keyword'], form)

  const scrollListRef = useRef<PageScrollListRef>(null)
  const deleteConfirmModalRef = useRef<DeleteConfirmModalRef>(null)
  const memorySubjectDetailModalRef = useRef<MemorySubjectDetailModalRef>(null)

  /** Navigate to user memory detail */
  const handleViewDetail = (id: string | number) => {
    switch (storageType) {
      case 'neo4j':
        navigate(`/user-memory/neo4j/${id}`)
        break;
      default:
        navigate(`/user-memory/${id}`)
    }
  }
  /** Navigate to memory configuration */
  const handleViewMemoryConfig = (e: React.MouseEvent) => {
    e.preventDefault();
    e.stopPropagation();
    navigate(`/memory`)
  }

  /** Copy value to clipboard and show success message */
  const handleCopy = (e: React.MouseEvent, value: string) => {
    e.preventDefault();
    e.stopPropagation();
    copy(value)
    message.success(t('common.copySuccess'))
  }

  /** Open delete confirmation modal */
  const handleDelete = (item: Data) => {
    deleteConfirmModalRef.current?.handleOpen(item);
  }

  // 获取用户显示名称
  const getUserName = (item: Data) => {
    return item?.end_user?.other_name && item?.end_user?.other_name !== '' 
      ? item?.end_user?.other_name 
      : item?.end_user?.id || ''
  }
  const [activeTab, setActiveTab] = useState<'all' | MemoryType>('all');
  const [sortField, setSortField] = useState<SortField>('default');
  const [sortOrder, setSortOrder] = useState<SortOrder>('asc');
  const formatTabItems = useMemo(() => {
    return ['all', 'long', 'short'].map(value => ({
      value,
      label: t(`userMemory.${value}TermMemory`),
    }))
  }, [t])
  const sortOptions = useMemo<{ value: SortField; label: string }[]>(() => [
    { value: 'default', label: t('userMemory.sortDefault') },
    { value: 'total', label: t('userMemory.sortByTotal') },
    { value: 'usage', label: t('userMemory.sortByUsage') },
    { value: 'name', label: t('userMemory.sortByName') },
  ], [t])
  const sortOrderLabel = t(sortOrder === 'desc' ? 'userMemory.sortDesc' : 'userMemory.sortAsc')
  /** Handle tab change */
  const handleChangeTab = (value: SegmentedProps['value']) => {
    setActiveTab(value as ('all' | MemoryType));
    form.resetFields()
  }
  /** Handle sort field change and apply that field's default order */
  const handleChangeSortField = (value: SortField) => {
    setSortField(value);
    setSortOrder(getDefaultSortOrder(value));
  }
  /** Toggle ascending/descending order */
  const handleToggleSortOrder = () => {
    setSortOrder(order => (order === 'desc' ? 'asc' : 'desc'));
  }

  const renderMemoryCard = (item: Data) => {
    const { end_user, memory_num, memory_config, tags = [], is_privacy_mode } = item as Data;
    const isPrivacyMode = !!is_privacy_mode
    const name = getUserName(item)
    const quotaStatus = formatQuotaStatus(memory_num?.active_count || 0, memory_num?.memory_limit || 0)
    const isShort = end_user?.label === 'short'
    return (
      <RbCard
        key={item.end_user?.id}
        title={() => <Flex gap={4}>
          <div className="rb:size-6 rb:text-center rb:font-semibold rb:leading-6 rb:rounded-md rb:text-white rb:bg-[#155EEF] rb:shrink-0">{name[0]}</div>

          <Tooltip title={name || '-'}><div className={`rb:flex-1 rb:text-ellipsis rb:overflow-hidden rb:whitespace-nowrap`}>{name || '-'}</div></Tooltip>
        </Flex>}
        extra={isPrivacyMode
          ? <Flex align="center" gap={4} className="rb:px-2! rb:py-1! rb:bg-gray-100 rb:rounded-md rb:text-gray-600 rb:text-[12px]">
              <div className="rb:size-3.5 rb:bg-cover rb:bg-[url('@/assets/images/login/lock.svg')]" />
              {t('userMemory.privacyMode')}
            </Flex>
          : <MoreDropdown
              items={[
                ...(isNeo4j ? [{
                  key: 'detail',
                  icon: <div className="rb:size-4 rb:bg-cover rb:cursor-pointer rb:bg-[url('@/assets/images/common/eye.svg')]" />,
                  label: t('userMemory.memorySubject'),
                  onClick: (info: Parameters<NonNullable<MenuProps['onClick']>>[0]) => {
                    info.domEvent?.stopPropagation();
                    memorySubjectDetailModalRef.current?.handleOpen(item);
                  },
                }] : []),
                ...(hasAction('business.user_memory:delete') ? [{
                  key: 'delete',
                  danger: true,
                  icon: <div className="rb:size-4 rb:bg-cover rb:cursor-pointer rb:bg-[url('@/assets/images/common/delete_red_big.svg')]" />,
                  label: t('common.delete'),
                  onClick: (info: Parameters<NonNullable<MenuProps['onClick']>>[0]) => {
                    info.domEvent?.stopPropagation();
                    handleDelete(item);
                  },
                }] : []),
              ]}
            />
        }
        headerType="border"
        headerClassName="rb:h-[48px]! rb:mx-4!"
        bodyClassName={isPrivacyMode ? 'rb:p-4! rb:h-[calc(100%-48px)]! rb:flex! rb:flex-1! rb:flex-col!' : 'rb:py-3! rb:px-4!'}
        className={`rb:h-full! ${isPrivacyMode ? '' : 'rb:cursor-pointer'}`}
        onClick={isPrivacyMode ? undefined : () => handleViewDetail(end_user?.id)}
      >
        {isPrivacyMode
          ? <Flex vertical align="center" justify="center" className="rb:flex-1! rb:min-h-60! rb:h-full! rb:bg-gray-100 rb:rounded-lg rb:py-10! rb:px-4! rb:text-center">
              <div className="rb:size-6 rb:mb-3 rb:bg-cover rb:bg-[url('@/assets/images/login/lock.svg')]" />
              <div className="rb:font-medium rb:text-gray-600">{t('userMemory.privacyModeTitle')}</div>
              <div className="rb:text-gray-500 rb:text-[12px] rb:mt-1">{t('userMemory.privacyModeDesc')}</div>
            </Flex>
          : <>
            <Flex align="center" gap={8} className="rb:mb-3! rb:w-full rb:cursor-pointer" onClick={(e) => handleCopy(e, end_user?.id || '')}>
              <div className="rb:text-gray-600">ID:</div>
              <Flex align="center" gap={4}>
                {end_user?.id || '-'}
                <span className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/common/copy_dark.svg')]"></span>
              </Flex>
            </Flex>

            {isNeo4j && (tags.length > 0
              ? <OverflowTags
                items={tags.map((tag: string) => <Tag key={tag} color="default">{tag}</Tag>)}
              />
              : <div className="rb:text-gray-600 rb:text-[12px] rb:leading-[22.5px]">{t('userMemory.noTags')}</div>
            )}
            <Row className="rb:mt-2!" gutter={[12, 12]}>
              <Col span={isNeo4j ? 12 : 24}>
                <RbStatistic title={t('userMemory.capacity')} value={memory_num?.total || 0} suffix={t('userMemory.memoryNum')} />
              </Col>
              {isNeo4j &&
                <Col span={12}>
                  <RbStatistic title={t('userMemory.memoryType')} value={end_user.label ? t(`userMemory.${end_user.label}TermMemory`) : '-'} />
                </Col>
              }
              {isNeo4j && isShort &&
                <Col span={24}>
                  <RbStatistic title={t('userMemory.expireTime')} value={end_user.expire_time ? formatDateTime(end_user.expire_time) : t('userMemory.neverExpires')} />
                </Col>
              }
            </Row>

            <Flex align="center" justify="space-between" className="rb:text-gray-600 rb:text-[12px] rb:mt-3!">
              <span>{t('userMemory.quota_occupation')}</span>
              {quotaStatus !== 'normal' && (
                <Tag
                  color={['overLimit', 'nearLimit'].includes(quotaStatus)
                    ? 'error'
                    : quotaStatus === 'warning'
                    ? 'warning'
                    : 'processing'}
                >{t(`userMemory.${quotaStatus}_simple`)}</Tag>
              )}
            </Flex>
            <StatusProgress
              status={quotaStatus}
              percent={100 * memory_num?.active_count / memory_num?.memory_limit}
            />
            {isNeo4j &&
              <div className="rb:relative rb:z-2 rb:mt-3 rb:bg-gray-100 rb:rounded-lg rb:py-2 rb:px-3 rb:leading-5" onClick={handleViewMemoryConfig}>
                <Flex align="center" justify="space-between" className="rb:text-gray-600">
                  {t('userMemory.memory_config_name')}
                  <div
                    className="rb:size-5 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/userMemory/arrow_right_dark.svg')]"
                  ></div>
                </Flex>
                <div className="rb:font-medium rb:text-gray-800 rb:mt-1">{memory_config?.memory_config_name || '-'}</div>
              </div>
            }
          </>
        }
      </RbCard>
    );
  };

  return (
    <Flex vertical gap={16} className="rb:h-full!">
      <EmbeddingAlert source="user" />
      <Form form={form}>
        <Flex align="center" justify="space-between">
          {isNeo4j &&
            <PageTabs
              value={activeTab}
              options={formatTabItems}
              onChange={handleChangeTab}
            />
          }
          <Flex gap={12} className="rb:mb-4">
            <Form.Item name="keyword" noStyle>
              <SearchInput
                placeholder={t('userMemory.searchPlaceholder')}
              />
            </Form.Item>
            <Flex gap={8} align="center">
              <Select
                value={sortField}
                onChange={handleChangeSortField}
                options={sortOptions}
                style={{ width: 136 }}
                aria-label={t('userMemory.sortField')}
              />
              <Tooltip title={sortField === 'default' ? undefined : sortOrderLabel}>
                <Button
                  icon={sortOrder === 'desc' ? <SortDescendingOutlined /> : <SortAscendingOutlined />}
                  disabled={sortField === 'default'}
                  onClick={handleToggleSortOrder}
                  aria-label={sortOrderLabel}
                />
              </Tooltip>
            </Flex>
          </Flex>
        </Flex>
      </Form>
      <PageScrollList<Data, Query>
        ref={scrollListRef}
        url={userMemoryListUrl}
        query={{
          keyword,
          label: isNeo4j && activeTab !== 'all' ? activeTab : undefined,
          sort: sortField === 'default' ? undefined : sortField,
          order: sortField === 'default' ? undefined : sortOrder,
        }}
        column={3}
        renderItem={(item) => renderMemoryCard(item)}
        heightClass="rb:flex-1!"
      />

      {isNeo4j &&
        <MemorySubjectDetailModal ref={memorySubjectDetailModalRef} />
      }

      {/* 删除确认弹窗 */}
      <DeleteConfirmModal
        ref={deleteConfirmModalRef}
        refreshTable={() => scrollListRef.current?.refresh()}
      />
    </Flex>
  );
}