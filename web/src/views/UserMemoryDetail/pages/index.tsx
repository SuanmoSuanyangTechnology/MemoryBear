import { type FC, useState, useMemo, useRef } from 'react'
import { useParams, useNavigate } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { Dropdown, Button, Flex, Space } from 'antd'

import PageHeader from '@/components/Layout/PageHeader'
import StatementDetail from './StatementDetail'
import ForgetDetail from './ForgetDetail'
import ImplicitDetail from './ImplicitDetail'
import ShortTermDetail from './ShortTermDetail'
import PerceptualDetail from './PerceptualDetail'
import EpisodicDetail from './EpisodicDetail'
import ExplicitDetail from './ExplicitDetail'
import WorkingDetail from './WorkingDetail'
import GraphDetail from './GraphDetail'
import { MemoryEvolutionEvent } from '@redbear/memory-brick'
import { request } from '@/utils/request';
import PrivateWrap from '@/components/PrivateWrap'


const MENU_LIST = ['PERCEPTUAL_MEMORY', 'WORKING_MEMORY', 'EMOTIONAL_MEMORY', 'SHORT_TERM_MEMORY', 'IMPLICIT_MEMORY', 'EPISODIC_MEMORY', 'EXPLICIT_MEMORY', 'FORGET_MEMORY']
const MENU_DESC_OBJ = {
  SHORT_TERM_MEMORY: 'memoryDetail.shortTermDescription',
  FORGET_MEMORY: 'memoryDetail.forgetDescription',
  EXPLICIT_MEMORY: 'memoryDetail.explicitDescription',
  IMPLICIT_MEMORY: 'memoryDetail.implicitDescription',
  EPISODIC_MEMORY: 'memoryDetail.episodicDescription'
}
/**
 * Detail page for user memory - renders different memory type views
 * based on the `type` route param
 */
const Detail: FC = () => {
  const { t } = useTranslation()
  const { id, type } = useParams()
  const navigate = useNavigate()
  // Refs for child components that support imperative refresh
  const forgetDetailRef = useRef<{ handleRefresh: () => void }>(null)
  const statementDetailRef = useRef<{ handleRefresh: () => void }>(null)
  const implicitDetailRef = useRef<{ handleRefresh: () => void }>(null)

  // Build dropdown menu items for switching between memory types
  const items = useMemo(() => {
    return MENU_LIST.map(key => ({ key, label: t(`userMemory.${key}`) }))
  }, [t])

  // Navigate to the selected memory type detail page
  const onClick = ({ key }: { key: string }) => {
    navigate(`/user-memory/detail/${id}/${key}`, { replace: true })
  }

  const [loading, setLoading] = useState(false)

  // Trigger refresh on the active memory type's child component
  const handleRefresh = () => {
    setLoading(true)
    let response: any = null
    switch(type) {
      case 'FORGET_MEMORY':
        forgetDetailRef.current?.handleRefresh()
        break;
      case 'EMOTIONAL_MEMORY':
        response = statementDetailRef.current?.handleRefresh()
        break
      case 'IMPLICIT_MEMORY':
        response = implicitDetailRef.current?.handleRefresh()
        break
    }

    // If the child returns a Promise, wait for it before clearing loading state
    if (response instanceof Promise) {
      response.finally(() => {
        setLoading(false)
      })
    } else {
      setLoading(false)
    }
  }
  if (type === 'REFLECT_LOGS') {
    return (
      <PrivateWrap>
        {() => <MemoryEvolutionEvent request={request} />}
      </PrivateWrap>
    );
  }

  if (type === 'GRAPH') {
    return <GraphDetail />
  }
  const handleGoBack = () => {
    navigate(`/user-memory/neo4j/${id}`, { replace: true })
  }

  return (
    <Flex vertical className="rb:h-full rb:w-full">
      <PageHeader
        title={
          <div>
            <Dropdown menu={{ items, onClick, selectedKeys: type ? [type] : [] }}>
              <Flex align="center" gap={8} className="rb:font-[MiSans-Bold] rb:font-bold rb:text-[16px] rb:leading-6 rb:cursor-pointer rb:group rb:w-fit">
                {type ? t(`userMemory.${type}`) : ''}
                <div
                  className="rb:size-4 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/userMemory/up_border.svg')] rb:group-hover:transform-[rotate(180deg)]"
                ></div>
              </Flex>
            </Dropdown>
            {MENU_DESC_OBJ[type as keyof typeof MENU_DESC_OBJ] && <div className="rb:text-[12px] rb:font-normal rb:text-gray-600">{t(MENU_DESC_OBJ[type as keyof typeof MENU_DESC_OBJ])}</div>}
          </div>
        }
        extra={
          <Space size={12}>
            {['FORGET_MEMORY', 'EMOTIONAL_MEMORY', 'IMPLICIT_MEMORY'].includes(type as string) &&
              <Button
                className="rb:px-2! rb:gap-0.5!"
                loading={loading}
                icon={<div className="rb:size-4 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/refresh_dark.svg')]"></div>}
                onClick={handleRefresh}
              >
                {t('common.refresh')}
              </Button>
            }
            <Button
              className="rb:px-2! rb:gap-0.5! rb:group"
              icon={<div className="rb:bg-[url('@/assets/images/workflow/return.svg')] rb:group-hover:bg-[url('@/assets/images/workflow/return_blue.svg')] rb:size-4 rb:bg-cover"></div>}
              onClick={handleGoBack}
            >
              {t('common.return')}
            </Button>
          </Space>
        }
      />
      <div className="rb:flex-1 rb:overflow-y-auto rb:p-3">
        {type === 'EMOTIONAL_MEMORY' && <StatementDetail ref={statementDetailRef} refresh={handleRefresh} />}
        {type === 'FORGET_MEMORY' && <ForgetDetail ref={forgetDetailRef} />}
        {type === 'IMPLICIT_MEMORY' && <ImplicitDetail ref={implicitDetailRef} refresh={handleRefresh} />}
        {type === 'SHORT_TERM_MEMORY' && <ShortTermDetail />}
        {type === 'PERCEPTUAL_MEMORY' && <PerceptualDetail endUserId={id} />}
        {type === 'EPISODIC_MEMORY' && <EpisodicDetail />}
        {type === 'WORKING_MEMORY' && <WorkingDetail />}
        {type === 'EXPLICIT_MEMORY' && <ExplicitDetail />}
      </div>
    </Flex>
  )
}

export default Detail