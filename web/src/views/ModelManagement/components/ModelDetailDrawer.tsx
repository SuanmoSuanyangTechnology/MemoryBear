/**
 * Detail drawer for a platform model.
 */

import { forwardRef, useEffect, useImperativeHandle, useState } from 'react';
import clsx from 'clsx';
import { Button, Flex } from 'antd';
import { useTranslation } from 'react-i18next';

import RbDrawer from '@/components/RbDrawer';
import { CAPABILITY_ORDER } from '../plazaConstants';
import {
  formatPlazaPrice,
  formatTokenRange,
  plazaPriceEntries,
} from '../plazaPricing';
import { plazaCls } from '../plazaStyles';
import {
  formatModalities,
  formatReleaseDate,
  formatTokens,
  formatTypeLabel,
} from '../plazaUtils';
import type {
  ModelDetailDrawerRef,
  PendingState,
  PlazaModel,
  PlazaPriceUnit,
} from '../plazaTypes';
import ModelEmblem from './ModelEmblem';

interface ModelDetailDrawerProps {
  models: PlazaModel[];
  pending: PendingState | null;
  onAdd: (model: PlazaModel) => void | Promise<boolean>;
  onRemove: (model: PlazaModel) => void | Promise<boolean>;
  canManage?: boolean;
}

const ModelDetailDrawer = forwardRef<ModelDetailDrawerRef, ModelDetailDrawerProps>(({
  models,
  pending,
  onAdd,
  onRemove,
  canManage = true,
}, ref) => {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [modelId, setModelId] = useState<string | null>(null);
  const [snapshot, setSnapshot] = useState<PlazaModel | null>(null);
  const liveModel = modelId ? models.find(item => item.id === modelId) ?? null : null;

  useEffect(() => {
    if (liveModel) setSnapshot(liveModel);
  }, [liveModel]);

  useImperativeHandle(ref, () => ({
    handleOpen: (nextModelId: string) => {
      setModelId(nextModelId);
      setSnapshot(models.find(item => item.id === nextModelId) ?? null);
      setOpen(true);
    },
  }), [models]);

  const model = liveModel ?? snapshot;
  if (!model) return null;

  const toggleAdded = () => {
    const result = model.is_added ? onRemove(model) : onAdd(model);
    Promise.resolve(result).then((changed) => {
      if (!changed) return;
      setSnapshot(prev => (
        prev && prev.id === model.id ? { ...prev, is_added: !prev.is_added } : prev
      ));
    });
  };

  const pendingAction = pending?.id === model.id ? pending.action : null;
  const capabilities = CAPABILITY_ORDER.filter(capability => model.capability?.includes(capability));
  const price = model.price;
  const locked = model.is_official && model.is_added;
  const footerHint = locked
    ? t('modelNew.officialLockedHint')
    : model.is_added
      ? t('modelNew.addedInWorkspace')
      : t('modelNew.gatewayHostedHint');

  return (
    <RbDrawer
      title={t('modelNew.modelDetail')}
      width={540}
      open={open}
      onClose={() => setOpen(false)}
      footer={(
        <Flex align="center" justify="space-between" gap={12}>
          <Flex align="center" gap={6} className={plazaCls.detailFooterHint}>
            {(locked || model.is_added) && (
              <span className={`${plazaCls.addedDot} ${plazaCls.addedDotIdle}`} />
            )}
            {footerHint}
          </Flex>
          {!locked && canManage && (
            <Button
              type={model.is_added ? 'default' : 'primary'}
              danger={model.is_added}
              loading={Boolean(pendingAction)}
              onClick={toggleAdded}
            >
              {model.is_added ? t('modelNew.cancelAdd') : t('common.add')}
            </Button>
          )}
        </Flex>
      )}
    >
      <Flex vertical gap={20}>
        <Flex align="flex-start" gap={14}>
          <ModelEmblem type={model.type} name={model.name} logo={model.logo} provider={model.provider} size="lg" />
          <div className={plazaCls.detailHeroBody}>
            <Flex align="center" wrap gap={8}>
              <h2 className={plazaCls.detailName}>{model.name}</h2>
            </Flex>
            <Flex align="center" wrap gap={6} className={plazaCls.detailMetaRow}>
              <span className={plazaCls.typePill}>{formatTypeLabel(model.type, t)}</span>
              {model.is_official && (
                <span className={plazaCls.officialBadge}>{t('modelNew.official')}</span>
              )}
            </Flex>
            <p className={plazaCls.detailDesc}>{model.description}</p>
          </div>
        </Flex>

        <section>
          <h3 className={plazaCls.detailSectionTitle}>{t('modelNew.modelPricing')}</h3>
          {!price ? (
            <div className={clsx(plazaCls.pricingGrid, plazaCls.pricingGridSingle)}>
              <div className={plazaCls.pricingCard}>
                <div className={plazaCls.pricingLabel}>{t('modelNew.inputPrice')}</div>
                <div className={plazaCls.pricingAmount}>—</div>
              </div>
            </div>
          ) : (
            (() => {
              const priceCard = (
                key: string,
                label: string,
                amount: number,
                unit: PlazaPriceUnit,
              ) => (
                <div key={key} className={plazaCls.pricingCard}>
                  <div className={plazaCls.pricingLabel}>{label}</div>
                  <div className={plazaCls.pricingAmount}>
                    {formatPlazaPrice(amount, unit)}
                    <span className={plazaCls.pricingUnit}>/ {t(`modelNew.unitName_${unit}`)}</span>
                  </div>
                </div>
              );

              if (price.method === 'tier') {
                const tiers = (price.tiers ?? []).filter(
                  tier => plazaPriceEntries(tier.values).length > 0,
                );
                return (
                  <div className={plazaCls.pricingTierList}>
                    {tiers.map((tier, index) => {
                      const entries = plazaPriceEntries(tier.values);
                      const previous = index > 0 ? tiers[index - 1].max_tokens : null;
                      const current = tier.max_tokens;
                      let range = '';
                      if (previous === null && current !== null) {
                        range = t('modelNew.tierRangeUpTo', { max: formatTokenRange(current) });
                      } else if (previous !== null && current !== null) {
                        range = t('modelNew.tierRangeBetween', {
                          min: formatTokenRange(previous),
                          max: formatTokenRange(current),
                        });
                      } else if (previous !== null && current === null) {
                        range = t('modelNew.tierRangeAbove', { min: formatTokenRange(previous) });
                      }
                      return (
                        <div key={`tier-${index}`} className={plazaCls.pricingTierGroup}>
                          <div className={plazaCls.pricingTierHeader}>
                            <span>{t('modelNew.tierIndexLabel', { index: index + 1 })}</span>
                            {range && (
                              <span className={plazaCls.pricingTierRange}>{`· ${range}`}</span>
                            )}
                          </div>
                          <div
                            className={clsx(
                              plazaCls.pricingGrid,
                              entries.length === 1 && plazaCls.pricingGridSingle,
                            )}
                          >
                            {entries.map(([key, amount]) => priceCard(
                              key,
                              t(`modelNew.priceField_${key}`, { defaultValue: key }),
                              amount,
                              price.unit,
                            ))}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                );
              }

              if (price.method === 'fixed') {
                const variants = (price.variants ?? []).filter(
                  variant => typeof variant.price === 'number' && Number.isFinite(variant.price),
                );
                const basePrice = typeof price.base_price === 'number' && Number.isFinite(price.base_price)
                  ? price.base_price
                  : undefined;
                const cards: Array<{ key: string; label: string; amount: number; unit: PlazaPriceUnit }> = [];
                if (variants.length > 0) {
                  if (
                    basePrice !== undefined
                    && !variants.some(variant => variant.price === basePrice && variant.unit === price.unit)
                  ) {
                    cards.push({
                      key: 'base',
                      label: t('modelNew.priceDefaultSpec'),
                      amount: basePrice,
                      unit: price.unit,
                    });
                  }
                  variants.forEach((variant, index) => {
                    cards.push({
                      key: `variant-${index}-${variant.spec ?? ''}`,
                      label: variant.spec || t('modelNew.priceDefaultSpec'),
                      amount: variant.price,
                      unit: variant.unit,
                    });
                  });
                } else if (basePrice !== undefined) {
                  cards.push({
                    key: 'base',
                    label: price.unit === 'per_second'
                      ? t('modelNew.durationBilling')
                      : t('modelNew.perCallBilling'),
                    amount: basePrice,
                    unit: price.unit,
                  });
                }
                return (
                  <div
                    className={clsx(
                      plazaCls.pricingGrid,
                      cards.length === 1 && plazaCls.pricingGridSingle,
                    )}
                  >
                    {cards.map(card => priceCard(card.key, card.label, card.amount, card.unit))}
                  </div>
                );
              }

              const entries = plazaPriceEntries(price.values);
              return (
                <div
                  className={clsx(
                    plazaCls.pricingGrid,
                    entries.length === 1 && plazaCls.pricingGridSingle,
                  )}
                >
                  {entries.map(([key, amount]) => priceCard(
                    key,
                    t(`modelNew.priceField_${key}`, { defaultValue: key }),
                    amount,
                    price.unit,
                  ))}
                </div>
              );
            })()
          )}
          <div className={plazaCls.pricingNote}>{t('modelNew.pricingNote')}</div>
        </section>

        <section>
          <h3 className={plazaCls.detailSectionTitle}>{t('modelNew.modelSpecs')}</h3>
          <div className={plazaCls.specsGrid}>
            {[
              { label: t('modelNew.contextWindow'), value: formatTokens(model.context_window) },
              { label: t('modelNew.maxOutput'), value: formatTokens(model.max_output_tokens) },
              { label: t('modelNew.inputModalities'), value: formatModalities(model.input_modalities, t) },
              { label: t('modelNew.outputModalities'), value: formatModalities(model.output_modalities, t) },
              { label: t('modelNew.releaseDate'), value: formatReleaseDate(model.released_at) },
              { label: t('modelNew.platformModel'), value: t('modelNew.platformModelValue') },
            ].map(item => (
              <div key={item.label} className={plazaCls.specCell}>
                <div className={plazaCls.specCellLabel}>{item.label}</div>
                <div className={plazaCls.specCellValue}>{item.value}</div>
              </div>
            ))}
          </div>
        </section>

        {capabilities.length > 0 && (
          <section>
            <h3 className={plazaCls.detailSectionTitle}>{t('modelNew.modelCapabilities')}</h3>
            <Flex wrap gap={6}>
              {capabilities.map(capability => (
                <span key={capability} className={plazaCls.detailCapChip}>
                  {t(`modelNew.${capability}`)}
                </span>
              ))}
            </Flex>
          </section>
        )}
      </Flex>
    </RbDrawer>
  );
});

ModelDetailDrawer.displayName = 'ModelDetailDrawer';

export default ModelDetailDrawer;
