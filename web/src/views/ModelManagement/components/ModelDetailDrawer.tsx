/**
 * Detail drawer for a platform model.
 */

import { forwardRef, useImperativeHandle, useState } from 'react';
import clsx from 'clsx';
import { Button, Flex } from 'antd';
import { useTranslation } from 'react-i18next';

import RbDrawer from '@/components/RbDrawer';
import { CAPABILITY_ORDER } from '../plazaConstants';
import { plazaCls } from '../plazaStyles';
import {
  formatModalities,
  formatPrice,
  formatReleaseDate,
  formatTokens,
  formatTypeLabel,
} from '../plazaUtils';
import type {
  ModelDetailDrawerRef,
  PendingState,
  PlazaModel,
} from '../plazaTypes';
import ModelEmblem from './ModelEmblem';

interface ModelDetailDrawerProps {
  models: PlazaModel[];
  pending: PendingState | null;
  onAdd: (model: PlazaModel) => void;
  onRemove: (model: PlazaModel) => void;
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
  const model = models.find(item => item.id === modelId) || null;

  useImperativeHandle(ref, () => ({
    handleOpen: (nextModelId: string) => {
      setModelId(nextModelId);
      setOpen(true);
    },
  }));

  if (!model) return null;

  const pendingAction = pending?.id === model.id ? pending.action : null;
  const capabilities = CAPABILITY_ORDER.filter(capability => model.capability?.includes(capability));
  const hasOutputPrice = model.sale_output !== null && model.sale_output !== undefined;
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
              onClick={() => (model.is_added ? onRemove(model) : onAdd(model))}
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
          <div className={clsx(plazaCls.pricingGrid, !hasOutputPrice && plazaCls.pricingGridSingle)}>
            <div className={plazaCls.pricingCard}>
              <div className={plazaCls.pricingLabel}>{t('modelNew.inputPrice')}</div>
              <div className={plazaCls.pricingAmount}>
                {formatPrice(model.sale_input)}
                <span className={plazaCls.pricingUnit}>/ {t('modelNew.perMillionTokens')}</span>
              </div>
            </div>
            {hasOutputPrice && (
              <div className={plazaCls.pricingCard}>
                <div className={plazaCls.pricingLabel}>{t('modelNew.outputPrice')}</div>
                <div className={plazaCls.pricingAmount}>
                  {formatPrice(model.sale_output)}
                  <span className={plazaCls.pricingUnit}>/ {t('modelNew.perMillionTokens')}</span>
                </div>
              </div>
            )}
          </div>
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
