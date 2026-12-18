/**
 * Group Model View
 * Displays composite/group models in card grid layout
 * Supports filtering and configuration
 */

import { useState, useEffect, forwardRef, useImperativeHandle } from 'react';
import clsx from 'clsx'
import { Button, Flex, Tooltip, Space } from 'antd'
import { useTranslation } from 'react-i18next';

import type { ProviderModelItem, ModelListItem, DescriptionItem, BaseRef } from './types'
import RbCard from '@/components/RbCard'
import { getModelNewList } from '@/api/models'
import PageEmpty from '@/components/Empty/PageEmpty';
import { formatDateTime } from '@/utils/format';
import Tag from '@/components/Tag'
import { formatModelType, getModelDisplayName } from './utils'
import { usePermission } from '@/hooks/usePermission';

/**
 * Group model list component
 */
const Group = forwardRef <BaseRef,{ query: any; handleEdit: (data: ModelListItem) => void; }>(({ query, handleEdit }, ref) => {
  const { t } = useTranslation();
  const { hasAction } = usePermission();
  const [list, setList] = useState<ModelListItem[]>([])
  useEffect(() => {
    getList()
  }, [query])
  /** Fetch group model list */
  const getList = () => {
    getModelNewList({
      ...query,
      is_composite: true,
    })
      .then(res => {
        const response = res as ProviderModelItem[]
        setList(response[0]?.models || [])
      })
  }
  /** Format model data for display */
  const formatData = (data: ModelListItem) => {
    return [
      {
        key: 'type',
        label: t(`modelNew.type`),
        children: data.type ? formatModelType(data.type) : '-',
      },
      {
        key: 'created_at',
        label: t(`modelNew.created_at`),
        children: data.created_at ? formatDateTime(data.created_at, 'YYYY-MM-DD HH:mm:ss') : '-',
      },
    ]
  }

  /** Expose methods to parent component */
  useImperativeHandle(ref, () => ({
    getList,
  }));

  return (
    <>
      {list.length === 0
        ? <PageEmpty />
        :(
          <div className="rb:grid rb:grid-cols-4 rb:gap-4">
            {list.map(item => (
              <RbCard
                key={item.id}
                avatarUrl={item.logo}
                avatarText={getModelDisplayName(item)?.[0]}
                title={<Flex vertical gap={6}>
                  <Tooltip title={getModelDisplayName(item)}>
                    <div className="rb:wrap-break-word rb:line-clamp-1">{getModelDisplayName(item)}</div>
                  </Tooltip>
                  <Space>
                    <Tag color={item.is_available ? 'success' : 'error'}>{item.is_available ? t(`common.statusEnabled`) : t(`common.statusDisabled`)}</Tag>
                  </Space>
                </Flex>}
                isNeedTooltip={false}
                footer={hasAction('tenant.models:composite:update_composite') ? <Button className="rb:h-9!" type="primary" ghost block onClick={() => handleEdit(item)}>{t('modelNew.configureBtn')}</Button> : null}
              >
                <Flex vertical gap={8}>
                  {formatData(item)?.map((description: DescriptionItem) => (
                    <Flex
                      key={description.key}
                      justify="space-between"
                      gap={12}
                      className="rb:text-[14px] rb:leading-5"
                    >
                      <span className="rb:whitespace-nowrap rb:text-gray-600">{(description.label as string)}</span>
                      <span className={clsx({
                        "rb:font-medium": description.key === 'type',
                      })}>{(description.children as string)}</span>
                    </Flex>
                  ))}
                </Flex>
              </RbCard>
            ))}
          </div>
        )
      }
    </>
  )
})

export default Group