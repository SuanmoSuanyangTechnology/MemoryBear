/**
 * ResourcePack Component
 *
 * Add-on resource packs:
 * - Left side: category list with switching
 * - Right side: current available total quota, expansion tier selection, purchase quantity and total
 * - Bottom cart bar: summarize selected resource packs and proceed to order confirmation
 *
 * @component
 */
import { useMemo, useState, useRef, useEffect, type FC } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Button, InputNumber, Popconfirm, Tooltip, message } from 'antd';
import clsx from 'clsx';
import { CheckCircleFilled } from '@ant-design/icons';
import { useNavigate } from 'react-router-dom';

import type { ResourcePack, ResourcePackTier, ResourceUsageItem } from './types';
import { billingUnits, getUnit } from './constant';
import { getResourcePacks } from '@/api/package';
import PackageIcon from './PackageIcon'
import { getQuotaUsage } from '@/api/user'

/** Generate unique key for cart item by resource pack ID */
const itemKey = (resourcePackId: string) => resourcePackId;


const getPackage = (key: string) => {
  return billingUnits.find((item) => item.key === key);
}
const ResourcePackage: FC = () => {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();

  const isZh = i18n.language?.startsWith('zh');
  const [resourcePacks, setResourcePacks] = useState<ResourcePack[]>([]);
  const [selectedResourcePack, setSelectedResourcePack] = useState<ResourcePack | null>(null);
  const [activeSpecTier, setActiveSpecTier] = useState<ResourcePackTier | null>(null);
  const [quantity, setQuantity] = useState(1);
  const [durationMultiplier, setDurationMultiplier] = useState(1);

  const getResourcePackList = async () => {
    getResourcePacks({page: 1, pagesize: 100})
      .then(res => {
        const resourcePackList = (res as { items: ResourcePack[] }).items || [];
        setResourcePacks(resourcePackList);
        setSelectedResourcePack(resourcePackList[0]);
      })
  }
  const [quotaUsage, setQuotaUsage] = useState<Record<string, ResourceUsageItem>>({});
  const getQuotaUsages = () => {
    getQuotaUsage().then(res => {
      setQuotaUsage(res as Record<string, ResourceUsageItem>);
    })
  }
  useEffect(() => {
    getResourcePackList();
    getQuotaUsages();
  }, []);

  useEffect(() => {
    if (selectedResourcePack) {
      setActiveSpecTier(selectedResourcePack.tiers[0]);
    }
  }, [selectedResourcePack]);

  const handleChangeTier = (tier: ResourcePackTier) => {
    const key = selectedResourcePack?.id || '';
    const current = cart[key];
    setActiveSpecTier(tier);
    setQuantity(current?.tiers?.[0]?.amount || 1);
    setDurationMultiplier(current?.tiers?.[0]?.duration_multiplier || 1);
  }

  const [cart, setCart] = useState<Record<string, ResourcePack>>({});
  const cartItems = useMemo(() => Object.values(cart), [cart]);
  const cartCount = cartItems.reduce((sum, item) => sum + (item.tiers?.[0]?.amount ?? 0), 0);
  const cartTotal = cartItems.reduce((sum, item) => {
    const tier = item.tiers[0]
    return sum + Number(tier.unit_price) * (tier.amount || 0) * (tier.duration_multiplier || 1)
  }, 0);
  // Update cart
  const handleAddToCart = () => {
    if (!selectedResourcePack || !activeSpecTier) return;
    const key = itemKey(selectedResourcePack.id);
    setCart(prev => {
      return {
        ...prev,
        [key]: {
          ...selectedResourcePack,
          tiers: [{
            ...activeSpecTier,
            amount: quantity,
            duration_multiplier: durationMultiplier,
          }],
        },
      };
    });
    message.success(t('package.confirmAddCart'));
  };
  /** Clear cart */
  const handleClearCart = () => {
    setCart({});
    setCartExpanded(false);
    message.success(t('package.cartCleared'));
  };
  /** Remove item from cart */
  const handleRemoveCartItem = (key: string) => {
    setCart(prev => {
      const next = { ...prev };
      delete next[key];
      return next;
    });
    // Collapse cart detail if empty after removal
    if (Object.keys(cart).length <= 1) setCartExpanded(false);
  };
  /** Update quantity of cart item */
  const handleUpdateCartQty = (key: string, qty: number | null) => {
    const current = cart[key];
    if (current) {
      if (current.tiers[0].tier_id === activeSpecTier?.tier_id) {
        setQuantity(qty ?? 0);
      }
    }
    setCart(prev => {
      const existing = cart[key];
      if (!existing) return prev;
      let tier = existing.tiers[0]
      tier = {
        ...tier,
        amount: qty ?? 0,
      };
      return {
        ...prev,
        [key]: { ...existing, tiers: [tier] },
      };
    });
  };
  // Go to checkout
  const handleCheckout = () => {
    if (cartCount < 1) return;
    navigate('/order-pay', {
      state: {
        resourcePacks: cartItems,
        jumpFrom: '/resource-pack',
      },
    });
  };

  const [cartExpanded, setCartExpanded] = useState(false);
  /** Whether cart detail panel is expanded and has content */
  const cartPanelOpen = cartExpanded && cartItems.length > 0;
  /** Measured cart panel height for dynamic two-column height calculation */
  const cartPanelRef = useRef<HTMLDivElement>(null);
  const [cartPanelHeight, setCartPanelHeight] = useState(0);
  useEffect(() => {
    if (!cartPanelOpen || !cartPanelRef.current) {
      setCartPanelHeight(0);
      return;
    }
    const el = cartPanelRef.current;
    const update = () => setCartPanelHeight(el.offsetHeight);
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, [cartPanelOpen, cartItems.length]);
  const handleSelectResourcePack = (resource: ResourcePack) => {
    if (resource.id === selectedResourcePack?.id) return;
    setSelectedResourcePack(resource);
    setQuantity(1);
    setDurationMultiplier(1);
  };

  const isHasAdd = useMemo(() => {
    return cartItems.find(item => item.id === selectedResourcePack?.id)
  }, [cartItems, selectedResourcePack])
  return (
    <Flex vertical gap={16} className="rb:relative rb:h-full! rb:min-h-0!">
      {/* Top description */}
      <Flex justify="space-between" align="start">
        <div>
          <h2 className="rb:text-[18px] rb:font-bold rb:mb-1">{t('package.resourcePackTitle')}</h2>
          <p className="rb:text-[13px] rb:text-gray-600">{t('package.resourcePackDesc')}</p>
        </div>
      </Flex>

      <Flex gap={16}
        align="stretch"
        className="rb:min-h-0"
        style={{ height: `calc(100% - 144px - ${cartPanelHeight}px)` }}
      >
        {/* Left category list */}
        <Flex vertical gap={8} className="rb:w-75 rb:shrink-0 rb:min-h-0 rb:overflow-y-auto rb:pr-1">
          {resourcePacks.map(resource => {
            const active = resource.id === selectedResourcePack?.id;
            const current = cartItems.find(item => item.id === resource.id);
            const inCartQty = current?.tiers?.[0]?.amount ?? 0;
            return (
              <Tooltip key={resource.id} title={isZh ? resource.name_zh : resource.name_en}>
                <Flex
                  key={resource.id}
                  align="center"
                  gap={12}
                  className={clsx(
                    'rb:cursor-pointer rb:rounded-[10px] rb:p-3! rb:transition-colors', {
                      'rb:bg-[#155EEF] rb:text-white': active,
                      'rb:bg-white rb:border rb:border-gray-200 rb:hover:border-[#155EEF]': !active,
                    },
                  )}
                  onClick={() => handleSelectResourcePack(resource)}
                >
                  <Flex
                    align="center"
                    justify="center"
                    className="rb:shrink-0 rb:size-8 rb:rounded-lg"
                    style={{ backgroundColor: active ? 'rgba(255,255,255,0.12)' : '#F4F5F7' }}
                  >
                    <PackageIcon iconKey={getPackage(resource.billing_units[0])?.icon as string} color={active ? '#FFFFFF' : '#155EEF'} />
                  </Flex>
                  <div className="rb:min-w-0 rb:flex-1">
                    <div className="rb:text-[14px] rb:font-medium rb:truncate">{isZh ? resource.name_zh : resource.name_en}</div>
                    <div className={clsx('rb:text-[12px] rb:truncate', active ? 'rb:text-white/60' : 'rb:text-gray-600')}>
                      {isZh ? resource.description_zh : resource.description_en}
                    </div>
                  </div>
                  {inCartQty > 0 && (
                    <Tooltip title={t('package.inCartTip', { count: inCartQty })}>
                      <Flex
                        align="center"
                        justify="center"
                        className={clsx(
                          'rb:shrink-0 rb:min-w-5 rb:h-5 rb:px-1.5! rb:rounded-full rb:text-[12px] rb:font-medium',
                          active ? 'rb:bg-white rb:text-[#155EEF]' : 'rb:bg-[#155EEF] rb:text-white',
                        )}
                      >
                        x{inCartQty}
                      </Flex>
                    </Tooltip>
                  )}
                </Flex>
              </Tooltip>
            );
          })}
        </Flex>

        {/* Right configuration area */}
        {selectedResourcePack &&
          <Flex vertical gap={12} justify="space-between" className="rb:flex-1 rb:min-w-0 rb:min-h-0 rb:overflow-y-auto rb:bg-white rb:rounded-xl rb:border rb:border-gray-200">
            <Flex vertical gap={12}>
              {/* Category title + current available total quota */}
              <Flex justify="space-between" align="center" className="rb:border-b rb:border-gray-200 rb:py-3! rb:mx-4!">
                <Flex gap={12} align="center">
                  <Flex align="center" justify="center" className="rb:size-9 rb:rounded-lg rb:bg-[#F4F5F7]">
                    <PackageIcon iconKey={getPackage(selectedResourcePack.billing_units[0])?.icon as string} color="#155EEF" />
                  </Flex>
                  <div>
                    <div className="rb:text-[15px] rb:font-bold">{isZh ? selectedResourcePack.name_zh : selectedResourcePack.name_en}</div>
                    <div className="rb:text-[12px] rb:text-gray-600">{isZh ? selectedResourcePack.description_zh : selectedResourcePack.description_en}</div>
                  </div>
                </Flex>
                <div className="rb:rounded-[10px] rb:bg-[#F7F8FA] rb:px-4 rb:py-2">
                  <div className="rb:text-[12px] rb:text-gray-600 rb:mb-0.5">{t('package.currentTotalQuota')}</div>
                  <div className="rb:text-[16px]">
                    <span className="rb:font-bold rb:font-[MiSans-Bold]">{quotaUsage[selectedResourcePack?.billing_units[0]]?.limit ?? '--'}</span>
                    <span className="rb:font-medium">{t(`package.${getUnit(selectedResourcePack?.billing_units[0])}`)}</span>
                  </div>
                </div>
              </Flex>

              {/* Select expansion tier */}
              <Flex align="baseline" gap={8} className="rb:px-3!">
                <span className="rb:text-[14px] rb:font-medium">{t('package.chooseCategory')}</span>
                <span className="rb:text-[12px] rb:text-gray-600">{t('package.chooseCategoryDesc')}</span>
              </Flex>

              <div className="rb:px-3! rb:grid rb:grid-cols-3 rb:gap-3">
                {selectedResourcePack?.tiers.map(tier => {
                  const active = tier.tier_id === activeSpecTier?.tier_id;
                  return (
                    <div
                      key={tier.tier_id}
                      className={clsx(
                        'rb:relative rb:flex-1 rb:cursor-pointer rb:rounded-[10px] rb:px-4 rb:py-3 rb:transition-all',
                        active ? 'rb:border rb:border-[#155EEF]' : 'rb:border rb:border-gray-200 rb:hover:border-[#155EEF]',
                      )}
                      onClick={() => handleChangeTier(tier)}
                    >
                      {active && (
                        <CheckCircleFilled className="rb:absolute rb:top-3 rb:right-3 rb:text-[16px]!" />
                      )}
                      <div className="rb:text-[18px] rb:font-bold">
                        + {tier.quota_grants?.[selectedResourcePack?.billing_units[0]]} {t(`package.${getUnit(selectedResourcePack?.billing_units[0])}`)}
                      </div>
                      <div className="rb:text-[12px] rb:text-gray-600 rb:mt-1 rb:mb-2">{t('package.perShareQuota')}</div>
                      <div className="rb:text-[14px] rb:font-medium">
                        ¥{tier.unit_price} <span className="rb:text-[12px] rb:text-gray-600">/ {t(`package.${tier.billing_cycle}`)}</span>
                      </div>
                    </div>
                  );
                })}
              </div>
            </Flex>

            {/* Quantity + duration + total + add to cart */}
            <Flex justify="space-between" align="center" className="rb:border-t rb:border-gray-200 rb:py-3! rb:mx-4!">
              <Flex align="center" gap={12}>
                <Flex align="center" gap={12}>
                  <span className="rb:text-[13px] rb:text-gray-600">{t('package.buyQuantity')}</span>
                  <InputNumber
                    min={1}
                    max={120}
                    precision={0}
                    value={quantity}
                    controls={true}
                    onChange={val => setQuantity(Number(val) || 1)}
                    className="rb:w-30"
                  />
                </Flex>
                <Flex align="center" gap={12}>
                  <span className="rb:text-[13px] rb:text-gray-600">{t('package.duration')}</span>
                  <InputNumber
                    min={1}
                    max={120}
                    precision={0}
                    value={durationMultiplier}
                    controls={true}
                    suffix={activeSpecTier ? t(`package.${activeSpecTier.billing_cycle}`) : undefined}
                    onChange={val => setDurationMultiplier(Number(val) || 1)}
                    className="rb:w-35"
                  />
                </Flex>
              </Flex>
              <Flex align="center" gap={20}>
                {activeSpecTier &&
                  <div className="rb:text-right">
                    <div className="rb:text-[12px] rb:text-gray-600">
                      {t('package.addQuota')}
                      {selectedResourcePack?.billing_units.map(key => {
                        return `${Number(activeSpecTier.quota_grants?.[key] ?? 0) * quantity * durationMultiplier} ${t(`package.${getUnit(key)}`)}`;
                      }).join(' + ')}
                    </div>
                    <div className="rb:text-[20px] rb:font-bold">¥{(Number(activeSpecTier.unit_price ?? 0) * quantity * durationMultiplier).toFixed(2)}</div>
                  </div>
                }
                <Button
                  type="primary"
                  className="rb:h-10! rb:rounded-lg! rb:bg-[#155EEF]! rb:border-0! rb:hover:opacity-80!"
                  onClick={handleAddToCart}
                >
                  {isHasAdd ? t('package.confirmUpdateCart') :t('package.confirmAddCart')}
                </Button>
              </Flex>
            </Flex>
          </Flex>
        }
      </Flex>

      {/* Bottom cart bar */}
      <Flex
        align="center"
        justify="space-between"
        className="rb:absolute rb:bottom-0 rb:-left-3 rb:-right-3 rb:h-16 rb:px-5! rb:bg-white"
      >
        <Flex align="center" gap={16} className="rb:cursor-pointer" onClick={() => setCartExpanded(v => !v)}>
          <div className="rb:text-[13px] rb:text-gray-600">{t('package.cartAddedItems', { count: cartItems.length })}</div>
          
          <Flex
            align="center"
            justify="center"
            className={clsx("rb:p-1! rb:rounded-lg rb:border rb:border-gray-200 rb:hover:border-[#155EEF]", {
              'rb:border-[#155EEF]!': cartExpanded,
            })}
          >
            <div
              className={clsx("rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/common/arrow_up.svg')]", {
                'rb:rotate-180': cartExpanded,
              })}
            />
          </Flex>
        </Flex>
        <Flex gap={12} align="center">
          <div className="rb:text-[14px]">
            {t('package.cartTotal')} <span className="rb:text-[20px] rb:font-bold">¥ {cartTotal.toFixed(2)}</span>
          </div>
          <Button
            type="primary"
            disabled={cartCount < 1}
            className="rb:h-10! rb:rounded-lg! rb:bg-[#155EEF]! rb:border-0! rb:hover:opacity-80! rb:disabled:bg-gray-200!"
            onClick={handleCheckout}
          >
            {t('package.goToOrder')}
          </Button>
        </Flex>
      </Flex>

      {/* Cart detail popup */}
      {cartPanelOpen && (
        <div ref={cartPanelRef} className="rb:absolute rb:bottom-16 rb:-left-3 rb:-right-3 rb:bg-white rb:border-b rb:border-gray-200 rb:p-4">
          <Flex justify="space-between" align="center" className="rb:pb-3!">
            <span className="rb:text-[14px] rb:font-medium">
              {t('package.cartListTitle')}
              <span className="rb:text-[12px] rb:text-gray-600 rb:ml-2">{t('package.cartAddedItems', { count: cartItems.length })}</span>
            </span>

            <Flex align="center" gap={12}>
              <Popconfirm
                title={t('package.clearCartConfirm')}
                okText={t('common.confirm')}
                cancelText={t('common.cancel')}
                onConfirm={handleClearCart}
              >
                <Button type="text" size="small" danger
                  icon={<div className="rb:size-4.5 rb:bg-cover rb:bg-[url('@/assets/images/common/delete_red.svg')]" />}
                >
                  {t('package.clearCart')}
                </Button>
              </Popconfirm>

              <div
                className="rb:cursor-pointer rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/common/close_grey.svg')]"
                onClick={() => setCartExpanded(v => !v)}
              />
            </Flex>
          </Flex>

          <Flex vertical gap={12} className="rb:max-h-70 rb:overflow-y-auto">
            {cartItems.map((item, index) => {
              const key = itemKey(item.id);
              const tier = item.tiers[0];
              return (
                <Flex key={key} justify="space-between" align="center" gap={12}
                  className={clsx({
                    'rb:border-t rb:border-gray-200 rb:pt-3!': index > 0,
                  })}
                >
                  <Flex align="center" gap={10} className="rb:min-w-0 rb:flex-1">
                    <Flex align="center" justify="center" className="rb:shrink-0 rb:size-7 rb:rounded-lg rb:bg-[#F4F5F7]">
                    <PackageIcon iconKey={getPackage(item.billing_units[0])?.icon as string} />
                    </Flex>
                    <div className="rb:min-w-0">
                      <div className="rb:text-[13px] rb:truncate">{isZh ? item.name_zh : item.name_en}</div>
                      <div className="rb:text-[12px] rb:text-gray-600">
                        {item.billing_units.map(key => {
                          const shareText = `${tier.amount || 0}${isZh ? '' : ' '}${t('package.share')}`
                          const durationText = `${tier.duration_multiplier || 1}${isZh ? '' : ' '}${t(`package.${tier.billing_cycle}`)}`
                          return `+ ${tier.quota_grants[key]} ${t(`package.${getUnit(key)}`)} * ￥${tier.unit_price}/${t(`package.${tier.billing_cycle}`)}· ${shareText} × ${durationText}`
                        }).join(' + ')}
                      </div>
                    </div>
                  </Flex>
                  <InputNumber
                    min={1}
                    max={120}
                    precision={0}
                    size="small"
                    value={tier.amount}
                    controls={true}
                    className="rb:w-23 rb:shrink-0"
                    onChange={val => handleUpdateCartQty(key, val as number | null)}
                  />
                  <span className="rb:w-20 rb:shrink-0 rb:text-right rb:text-[13px] rb:font-medium">
                    ¥ {(Number(tier.unit_price) * (tier.amount || 0) * (tier.duration_multiplier || 1)).toFixed(2)}
                  </span>
                  <Button
                    type="text"
                    size="small"
                    className="rb:shrink-0 rb:text-gray-600! rb:hover:text-[#F5222D]!"
                    icon={<div className="rb:size-4.5 rb:bg-cover rb:bg-[url('@/assets/images/common/delete_red.svg')]" />}
                    onClick={() => handleRemoveCartItem(key)}
                  />
                </Flex>
              );
            })}
          </Flex>
        </div>
      )}
    </Flex>
  );
};

export default ResourcePackage;
