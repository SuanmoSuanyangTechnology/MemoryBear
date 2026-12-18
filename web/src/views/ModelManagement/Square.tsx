/**
 * Model Square View
 * Displays public model marketplace grouped by provider
 * Allows adding models and viewing details
 */

import { useState, useEffect, forwardRef, useImperativeHandle } from 'react';
import { Button, Space, App, Flex, Tooltip } from 'antd'
import { UsergroupAddOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import type { ModelPlaza, ModelPlazaItem, BaseRef } from './types'
import RbCard from '@/components/RbCard'
import { getModelPlaza, addModelPlaza } from '@/api/models'
import PageEmpty from '@/components/Empty/PageEmpty';
import Tag from '@/components/Tag';
import { getLogoUrl, formatModelType, getModelDisplayName } from './utils'
import { usePermission } from '@/hooks/usePermission';

/**
 * Model square component
 */
const ModelSquare = forwardRef <BaseRef, { query: any; }>(({ query }, ref) => {
  const { t } = useTranslation();
  const { hasAction } = usePermission();
  const { message } = App.useApp()
  const [list, setList] = useState<ModelPlaza[]>([])
  useEffect(() => {
    getList()
  }, [query])
  /** Fetch model plaza list */
  const getList = () => {
    getModelPlaza(query)
      .then(res => {
        const response = res as ModelPlaza[]
        setList(response || [])
        if (!activeProvider) {
          setActiveProvider(response[0]?.provider || null)
        }
      })
  }

  /** Add model to workspace */
  const handleAdd = (item: ModelPlazaItem) => {
    addModelPlaza(item.id)
      .then(() => {
        message.success(`${getModelDisplayName(item)}${t('modelNew.addSuccess')}`)
        getList()
      })
  }

  /** Expose methods to parent component */
  useImperativeHandle(ref, () => ({
    getList,
  }));

  const [activeProvider, setActiveProvider] = useState<string | null>(null)
  return (
    <>
      {list.length === 0
        ? <PageEmpty />
        : <>
          <Space size={8} className="rb:mb-3!">
            {list.map(vo => (
              <div
                key={vo.provider}
                className={clsx('rb:border rb:border-gray-200 rb:rounded-full rb:px-2 rb:py-1 rb:cursor-pointer', {
                  'rb:text-white rb:bg-primary-600': activeProvider === vo.provider,
                  'rb:text-gray-900 rb:bg-white': activeProvider !== vo.provider,
                })}
                onClick={() => setActiveProvider(vo.provider)}
              >{String(vo.provider).charAt(0).toUpperCase() + String(vo.provider).slice(1)}</div>
            ))}
          </Space>
          {list.filter(vo => vo.provider === activeProvider).map(vo => (
            <div key={vo.provider} className="rb:max-h-[calc(100%-44px)] rb:overflow-y-auto">
              <div className="rb:grid rb:grid-cols-3 rb:gap-4">
                {vo.models.map(item => (
                  <RbCard
                    key={item.id}
                    avatarUrl={getLogoUrl(item.logo)}
                    avatarText={getModelDisplayName(item)?.[0]}
                    title={
                      <Flex justify="space-between" gap={16}>
                        <Flex vertical gap={6}>
                          <Tooltip title={getModelDisplayName(item)}>
                            <div className="rb:wrap-break-word rb:line-clamp-1">{getModelDisplayName(item)}</div>
                          </Tooltip>
                          <Space size={8} className="rb:mt-1!">
                            <Tag>{formatModelType(item.type)}</Tag>
                            {item.is_official && <Tag color="success">{t(`modelNew.official`)}</Tag>}
                          </Space>
                        </Flex>
                        {hasAction('tenant.models:model_plaza:add_model') && <Button
                          size="small"
                          disabled={item.is_added || item.is_deprecated}
                          onClick={() => handleAdd(item)}
                        >{item.is_deprecated ? t('modelNew.deprecated') : '+'}</Button>}
                    </Flex>
                    }
                    isNeedTooltip={false}
                    footer={<Flex justify="space-between" align="center" className="rb:text-gray-600 rb:text-[12px]">
                      @{String(item.provider).charAt(0).toUpperCase() + String(item.provider).slice(1)}
                      <Space size={4}><UsergroupAddOutlined /> {item.add_count}</Space>
                    </Flex>}
                  >
                    <Tooltip title={item.description}>
                      <div className="rb:h-10 rb:leading-5 rb:wrap-break-word rb:line-clamp-2">{item.description}</div>
                    </Tooltip>

                    <Flex gap={8} wrap align="center" className="rb:mt-2!">
                      <Flex gap={6}>
                        {item.tags?.slice(0, 2).map((type, i) => (
                          <div key={i} className="rb:bg-gray-100 rb:rounded-md rb:py-px rb:px-1 rb:text-[12px] rb:leading-4.5">{type}</div>
                        ))}
                      </Flex>
                      {item.tags.length > 2 && (
                        <Tooltip
                          title={<Flex wrap gap={6}>{item.tags?.slice(2, item.tags.length).map((type, i) => (
                            <div key={i} className="rb:bg-gray-100 rb:rounded-md rb:py-px rb:px-1 rb:text-[12px] rb:leading-4.5 rb:text-gray-900">{type}</div>
                          ))}</Flex>}
                          color="white"
                          placement="bottom"
                        >
                          <div className="rb:bg-gray-100 rb:rounded-md rb:py-px rb:px-1 rb:text-[12px] rb:leading-4.5">+{item.tags.length - 2}</div>
                        </Tooltip>
                      )}
                    </Flex>
                  </RbCard>
                ))}
              </div>
            </div>
          ))}
        </>
      }
    </>
  )
})

export default ModelSquare