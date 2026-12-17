/*
 * @Author: ZhaoYing 
 * @Date: 2026-04-14 11:34:42 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-10-30 15:08:03
 */
/**
 * Package Component
 * 
 * Package management page with:
 * - Tabs for SaaS Personal and Commercial Deployment
 * - Package cards showing features and pricing
 * - Edit and delete actions
 * 
 * @component
 */

import { useRef, useMemo, useState, useEffect, type FC } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Flex, Tooltip, Divider, Button, type SegmentedProps } from 'antd';
import clsx from 'clsx';
import Icon from '@ant-design/icons'
import { useNavigate } from 'react-router-dom';

import type { Package } from './types'
import { getPackageList, getResourcePacks } from '@/api/package';
import PageTabs from '@/components/PageTabs'
import { billingUnits } from './constant'
import RbCard from '@/components/RbCard/Card'
import ResourcePackage from './ResourcePackage'
import PackActivity from './PackActivity'
import { planCredit } from './billing'
import BodyWrapper from '@/components/Empty/BodyWrapper'
import { useI18n } from '@/store/locale'
import { useUser } from '@/store/user'
import { useSubscription } from '@/store/subscription'
import PackageIcon from './PackageIcon'
import { isPrivateAvailable } from '@/utils/private'

import arrowSvg from '@/assets/images/package/arrow.svg?react'

const btnClassNames = {
  permanent_free: 'rb:h-10! rb:rounded-lg!',
  default: 'rb:h-10! rb:rounded-lg! rb:text-white! rb:border-0! rb:hover:border-0! rb:hover:opacity-[0.8] rb:shrink-0',
}

export const UnitWrapper = ({ titleKey, value, icon, unit, theme_color = '#171719' }: { titleKey: string; value?: number | string | null; icon: string; unit?: string; theme_color?: string; }) => {
  const { t } = useTranslation();

  return (
    <Flex key={titleKey} align="start" gap={16}>
      <Flex
        align="center"
        justify="center"
        className="rb:mt-1! rb:shrink-0 rb:rounded-lg rb:size-7"
        style={{ backgroundColor: `${theme_color}14` }}
      >
        <PackageIcon iconKey={icon} color={theme_color} />
      </Flex>
      <div className="rb:text-[13px] rb:leading-4.5">
        <div className="rb:text-[#5F6266]">{t(`package.${titleKey}`)}</div>
        <div>
          {value === null && t('package.unlimited')}
          {value === undefined && '—'}
          {value != null && <>{value} {unit ? t(`package.${unit}`) : ''}</>}
        </div>
      </div>
    </Flex>
  )
}

const Package: FC = () => {
  const { t } = useTranslation();
  const navigate = useNavigate();

  const { language } = useI18n()
  const { user } = useUser();
  const [data, setData] = useState<Package[]>([])
  const scrollRef = useRef<HTMLDivElement>(null)
  const CARD_WIDTH = 360
  const GAP = 12
  const [visibleCount, setVisibleCount] = useState(3)
  const [dataReady, setDataReady] = useState(false)

  useEffect(() => {
    const calcVisible = () => {
      if (!scrollRef.current) return
      const w = scrollRef.current.offsetWidth
      setVisibleCount(Math.max(1, Math.floor((w + GAP) / (CARD_WIDTH + GAP))))
    }
    
    if (!dataReady) return

    // Use RAF to ensure DOM is rendered
    const rafId = requestAnimationFrame(() => {
      calcVisible()
    })
    
    window.addEventListener('resize', calcVisible)
    return () => {
      cancelAnimationFrame(rafId)
      window.removeEventListener('resize', calcVisible)
    }
  }, [dataReady])

  const [activeTab, setActiveTab] = useState('saas_personal');
  const [hasResourcePacks, setHasResourcePacks] = useState(false);

  const categories = useMemo(() => {
    const cats = [...new Set(data.map(p => p.category))]
    return cats
  }, [data])

  const formatTabItems = useMemo(() => {
    const items = (['saas_personal', 'commercial_deployment'] as const)
      .filter(v => categories.includes(v))
      .map(value => ({ value, label: t(`package.${value}`) }))
    return hasResourcePacks
      ? [...items, { value: 'upgrade_package', label: t('package.upgrade_package') }]
      : items
  }, [t, categories, hasResourcePacks])

  const showTabs = categories.length > 1 || hasResourcePacks

  const handleChangeTab = (value: SegmentedProps['value']) => {
    setActiveTab(value as string);
  }

  const { subscription: curPkg, fetchSubscription } = useSubscription()
  const [subscriptionReady, setSubscriptionReady] = useState(false)
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  const canBuyPacks = isPrivateAvailable && (user?.permissions?.includes('pricing') || user?.permissions?.includes('all'))

  useEffect(() => {
    let active = true
    setFailed(false)
    getPackageList({ status: true }).then(res => {
      if (active) setData((res as Package[]) ?? [])
    }).catch(() => { if (active) setFailed(true) })
      .finally(() => { if (active) setDataReady(true) })
    if (isPrivateAvailable) {
      fetchSubscription().then(() => { if (active) setSubscriptionReady(true) })
        .catch(() => { if (active) setFailed(true) })
    }
    return () => { active = false }
  }, [fetchSubscription, retry])

  useEffect(() => {
    if (!canBuyPacks) {
      setHasResourcePacks(false)
      setActiveTab(current => current === 'upgrade_package' ? 'saas_personal' : current)
      return
    }
    let active = true
    getResourcePacks({ page: 1, pagesize: 1 }).then(res => {
      if (active) setHasResourcePacks((res as { items: unknown[] })?.items?.length > 0)
    }).catch(() => { if (active) setFailed(true) })
    return () => { active = false }
  }, [canBuyPacks, retry])

  useEffect(() => {
    if (dataReady && hasResourcePacks && !categories.length) setActiveTab('upgrade_package')
    if (categories.length > 0 && activeTab !== 'upgrade_package' && !categories.includes(activeTab as Package['category'])) {
      setActiveTab(categories[0])
    }
  }, [categories, activeTab, hasResourcePacks, dataReady])

  const getKeyWithLanguage = (key: string) => {
    return (language === 'en' ? `${key}_en` : key) as keyof Package
  }

  const filteredData = useMemo(() => data.filter(p => p.category === activeTab), [data, activeTab])

  const [currentPage, setCurrentPage] = useState(0)
  const totalPages = visibleCount > 0 ? Math.ceil(filteredData.length / visibleCount) : 1
  const showArrows = totalPages > 1
  const pageData = filteredData.slice(currentPage * visibleCount, (currentPage + 1) * visibleCount)

  useEffect(() => {
    setCurrentPage(0)
  }, [activeTab, visibleCount, filteredData])

  const handleChoosePlan = (pkg: Package) => {
    switch(pkg.billing_cycle) {
      case 'permanent_free':
        navigate(user.current_workspace_id ? '/' : '/space');
        break
      case 'local_deployment':
        window.open(`https://docs.redbearai.com/s/${language || 'en'}-memorybear`, '_blank')
        break
      default:
        if (!curPkg?.package_plan_id || curPkg.package_plan?.billing_cycle === 'permanent_free') {
          navigate(`/order-pay`, {
            state: {
              ...pkg,
              jumpFrom: 'purchase'
            }
          });
        } else {
          navigate(`/order-pay`, {
            state: {
              ...pkg,
              expired_at: curPkg.expired_at,
              jumpFrom: curPkg?.package_plan_id === pkg.id ? 'renewal' : '/upgrade'
            }
          });
        }
        break
    }
  };
  /** Navigate to order history */
  const goToHistory = () => {
    navigate('/orders');
  }

  const isHasTop = isPrivateAvailable || showTabs
  return (
    <Flex vertical gap={16} className="rb:h-full! rb:min-h-0! rb:overflow-hidden!">
      {isHasTop &&
        <Flex gap={8} wrap justify={showTabs ? "space-between" : 'end'}>
          {showTabs &&
            <PageTabs
              value={activeTab}
              options={formatTabItems}
              onChange={handleChangeTab}
            />
          }
          {isPrivateAvailable &&
            <Flex wrap gap={8}>
              {canBuyPacks && <PackActivity admin={!!user?.is_superuser} />}
              <Button className="rb:group" onClick={goToHistory}>
                <div
                  className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/order/order.svg')] rb:group-hover:bg-[url('@/assets/images/order/order_hover.svg')]"
                ></div>
                {t('pricing.orderHistory')}
              </Button>
              <Button
                onClick={() => navigate('/account')}
              >{t('package.viewOwnedResource')}</Button>
            </Flex>
          }
        </Flex>
      }
      {failed && <Alert type="warning" showIcon message={t('package.loadFailure')}
        action={<Button onClick={() => setRetry(n => n + 1)}>{t('package.retryLoad')}</Button>} />}
      {canBuyPacks && activeTab === 'upgrade_package' ? (
        <ResourcePackage />
      ) : (
        <BodyWrapper loading={!dataReady} empty={filteredData.length < 1}>
          <div ref={scrollRef} className="rb:relative rb:mx-9 rb:flex-1 rb:min-h-0!">
            {showArrows && (
              <Flex
                align="center"
                justify="center"
                className={clsx("rb:absolute rb:-left-6 rb:top-1/2 rb:-translate-y-1/2 rb:-translate-x-3 rb:z-10 rb:h-25 rb:rounded-lg rb:w-6 rb:bg-[rgba(255,255,255,0.6)] rb:border rb:border-[rgba(255,255,255,0.6)]", {
                  'rb:hover:border-primary-600 rb:cursor-pointer': currentPage > 0,
                  'rb:cursor-not-allowed': currentPage === 0
                })}
                onClick={() => {
                  if (currentPage === 0) return
                  setCurrentPage(p => p - 1)
                }}
              >
                <Icon component={arrowSvg} style={{ color: currentPage === 0 ? '#E1E2E7' : '#171719', fontSize: 24 }} />
              </Flex>
            )}

            <Flex gap={GAP} justify="center" className="rb:h-full! rb:min-h-0! rb:overflow-hidden!">
              {pageData.map((pkg) => (
                <div key={pkg.id} style={{ width: CARD_WIDTH, flexShrink: 0 }} className="rb:h-full! rb:min-h-0! rb:overflow-hidden!">
                  <RbCard
                    className="rb:h-full! rb:hover:shadow-[0px_4px_10px_0px_rgba(0,0,0,0.12)]!"
                    bodyClassName="rb:p-0! rb:pb-4! rb:h-full! rb:overflow-hidden!"
                    headerClassName="rb:min-h-0!"
                  >
                    <Flex vertical className="rb:px-5! rb:pt-4! rb:h-full! rb:overflow-hidden!">
                      <div className="rb:h-25!">
                        {/* Header */}
                        <Flex justify="space-between" align="start" className="rb:mb-1!">
                          <Tooltip title={String(pkg[getKeyWithLanguage('name')] ?? '')}>
                            <h3 className="rb:text-[18px] rb:font-bold rb:text-[MiSans-Bold] rb:w-54.5 rb:line-clamp-2" style={{ color: pkg.theme_color }}>
                              {String(pkg[getKeyWithLanguage('name')] ?? '')}
                            </h3>
                          </Tooltip>
                        </Flex>

                        {/* Subtitle */}
                        <Tooltip title={String(pkg[getKeyWithLanguage('core_value')] ?? '')}>
                          <p className="rb:text-[#5B6167] rb:mb-4 rb:line-clamp-1">
                            {String(pkg[getKeyWithLanguage('core_value')] ?? '')}
                          </p>
                        </Tooltip>
                      </div>

                      {/* Price */}
                      <div className="rb:h-10 rb:mb-4">
                        {pkg.billing_cycle !== 'permanent_free' && <>
                          <span className="rb:text-[#5B6167] rb:inline-block rb:leading-5 rb:pt-3.25 rb:pb-1.75 rb:mr-1">¥</span>
                          <span className="rb:text-[28px] rb:text-[MiSans-Bold] rb:font-bold rb:leading-10">{pkg.price}</span>
                        </>}
                        {pkg.billing_cycle && (
                          <span className={clsx({
                            'rb:text-[28px] rb:text-[MiSans-Bold] rb:font-bold rb:leading-10': pkg.billing_cycle === 'permanent_free',
                            'rb:text-[#5B6167] rb:inline-block rb:leading-5 rb:pt-3.25 rb:pb-1.75 rb:ml-1': pkg.billing_cycle !== 'permanent_free'
                          })}>
                            {pkg.billing_cycle !== 'permanent_free' && ' /'}
                            {t(`package.${pkg.billing_cycle}`)}
                          </span>
                        )}
                      </div>

                      <Button
                        type={['permanent_free', 'local_deployment'].includes(pkg.billing_cycle) ? 'default' : 'primary'}
                        block
                        className={btnClassNames[['permanent_free', 'local_deployment'].includes(pkg.billing_cycle) ? 'permanent_free' : 'default']}
                        disabled={isPrivateAvailable && !subscriptionReady && ['monthly', 'quarterly', 'yearly'].includes(pkg.billing_cycle)}
                        onClick={() => handleChoosePlan(pkg)}
                      >
                        {pkg.billing_cycle === 'permanent_free'
                          ? t('pricing.startedBtn')
                          : pkg.billing_cycle === 'local_deployment'
                          ? t('pricing.contactBtn')
                          : t('pricing.choosePlanBtn')
                        }
                      </Button>

                      <Divider className="rb:my-4" />

                      {/* Features */}
                      <Flex gap={12} vertical
                        className="rb:mb-4! rb:overflow-y-auto rb:flex-1!"
                      >
                        {planCredit(pkg.credit_config, t) && <UnitWrapper titleKey="modelCredit" value={planCredit(pkg.credit_config, t)} icon="model" theme_color={pkg.theme_color} />}
                        {billingUnits.map(({ key, unit, icon }) => {
                          const value = pkg?.quotas?.[key as keyof Package['quotas']];
                          return (
                            <UnitWrapper
                              key={key}
                              titleKey={key}
                              value={value}
                              unit={unit}
                              icon={icon}
                              theme_color={pkg.theme_color}
                            />
                          )
                        })}
                        {pkg.tech_support && pkg[getKeyWithLanguage('tech_support')] && (
                          <UnitWrapper
                              titleKey="tech_support"
                              value={String(pkg[getKeyWithLanguage('tech_support')] ?? '')}
                              icon="technical_support"
                              theme_color={pkg.theme_color}
                            />
                        )}
                        {pkg.sla_compliance && pkg[getKeyWithLanguage('sla_compliance')] && (
                          <UnitWrapper
                            titleKey="sla"
                            value={String(pkg[getKeyWithLanguage('sla_compliance')] ?? '')}
                            icon="sla"
                            theme_color={pkg.theme_color}
                          />
                        )}
                      </Flex>
                    </Flex>
                  </RbCard>
                </div>
              ))}
            </Flex>

            {showArrows && (
              <Flex
                align="center"
                justify="center"
                className={clsx("rb:absolute rb:-right-12 rb:top-1/2 rb:-translate-y-1/2 rb:-translate-x-3 rb:z-10 rb:h-25 rb:rounded-lg rb:w-6 rb:bg-[rgba(255,255,255,0.6)] rb:border rb:border-[rgba(255,255,255,0.6)]", {
                  'rb:hover:border-primary-600 rb:cursor-pointer': currentPage < totalPages - 1,
                  'rb:cursor-not-allowed': currentPage >= totalPages - 1
                })}
                onClick={() => {
                  if (currentPage >= totalPages - 1) return
                  setCurrentPage(p => p + 1)
                }}
              >
                <Icon component={arrowSvg} className="rb:rotate-180" style={{ color: currentPage >= totalPages - 1 ? '#E1E2E7' : '#171719', fontSize: 24 }} />
              </Flex>
            )}
          </div>
        </BodyWrapper>
      )}
    </Flex>
  );
};

export default Package;