/**
 * Platform model card for the grid view.
 */

import { Flex, Tooltip } from 'antd';
import { RightOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import { CAPABILITY_ORDER } from '../plazaConstants';
import { formatPlazaPrice, summarizePlazaPrice } from '../plazaPricing';
import { plazaCls } from '../plazaStyles';
import {
  formatModalityArrow,
  formatTokens,
  formatTypeLabel,
} from '../plazaUtils';
import type { PendingAction, PlazaModel } from '../plazaTypes';
import ModelAction from './ModelAction';
import ModelEmblem from './ModelEmblem';

interface ModelCardProps {
  model: PlazaModel;
  pending?: PendingAction | null;
  onAdd: (model: PlazaModel) => void;
  onRemove: (model: PlazaModel) => void;
  onOpen: (model: PlazaModel) => void;
  canManage?: boolean;
}

const ModelCard = ({
  model,
  pending,
  onAdd,
  onRemove,
  onOpen,
  canManage = true,
}: ModelCardProps) => {
  const { t } = useTranslation();
  const capabilities = CAPABILITY_ORDER.filter(capability => model.capability?.includes(capability));
  const visibleCapabilities = capabilities.slice(0, 3);
  const extraCapabilities = capabilities.length - visibleCapabilities.length;
  const hasOutput = Boolean(model.max_output_tokens);
  const priceSummary = summarizePlazaPrice(model.price);
  const arrowSummary = formatModalityArrow(model.input_modalities, model.output_modalities, t);

  return (
    <Flex
      role="button"
      tabIndex={0}
      component="div"
      vertical
      aria-label={`${model.name} ${t('common.viewDetail')}`}
      onClick={() => onOpen(model)}
      onKeyDown={(event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          onOpen(model);
        }
      }}
      className={plazaCls.card}
    >
      <Flex align="flex-start" gap={10} className={plazaCls.cardTop}>
        <ModelEmblem type={model.type} name={model.name} logo={model.logo} provider={model.provider} size="md" />
        <div className={plazaCls.cardIdentity}>
          <Tooltip title={model.name}>
            <h3 className={plazaCls.cardName}>{model.name}</h3>
          </Tooltip>
          <Flex align="center" gap={6} className={plazaCls.cardSubline}>
            <span className={plazaCls.typePill}>{formatTypeLabel(model.type, t)}</span>
            {model.is_official && (
              <span className={plazaCls.officialBadge}>{t('modelNew.official')}</span>
            )}
          </Flex>
        </div>
        <ModelAction
          model={model}
          pending={pending}
          onAdd={onAdd}
          onRemove={onRemove}
          canManage={canManage}
        />
      </Flex>

      <Tooltip title={model.description}>
        <p className={plazaCls.cardDesc}>{model.description}</p>
      </Tooltip>

      <div className={plazaCls.metricStrip}>
        <div className={plazaCls.metricCol}>
          <Flex align="center" gap={3} className={plazaCls.metricLabel}>
            {t(hasOutput ? 'modelNew.contextAndOutput' : 'modelNew.contextWindow')}
          </Flex>
          <div className={plazaCls.metricValue}>
            {formatTokens(model.context_window)}
            {hasOutput && (
              <>
                <span className={plazaCls.metricSep}>/</span>
                {formatTokens(model.max_output_tokens)}
              </>
            )}
          </div>
        </div>
        <div className={`${plazaCls.metricCol} ${plazaCls.metricColDivider}`}>
          {priceSummary.kind === 'multimodal' ? (
            <>
              <div className={plazaCls.metricLabel}>{t('modelNew.multimodalPricing')}</div>
              <div className={plazaCls.metricValue}>
                {t('modelNew.priceDimensions', { count: priceSummary.dimensionCount })}
              </div>
            </>
          ) : priceSummary.kind === 'tier' ? (
            <>
              <div className={plazaCls.metricLabel}>
                {priceSummary.output !== undefined
                  ? t('modelNew.priceInOut')
                  : t('modelNew.inputPrice')}
                <span>
                  {`${t(`modelNew.unitSlash_${priceSummary.unit}`)} · ${t('modelNew.tierCount', { count: priceSummary.tierCount })}`}
                </span>
              </div>
              <div className={plazaCls.metricValue}>
                {priceSummary.input !== undefined
                  ? formatPlazaPrice(priceSummary.input, priceSummary.unit)
                  : '—'}
                {priceSummary.output !== undefined && (
                  <>
                    <span className={plazaCls.metricSep}>/</span>
                    {formatPlazaPrice(priceSummary.output, priceSummary.unit)}
                  </>
                )}
                <span className={plazaCls.metricUnit}>{t('modelNew.priceFrom')}</span>
              </div>
            </>
          ) : priceSummary.kind === 'fixed' ? (
            <>
              <div className={plazaCls.metricLabel}>
                {priceSummary.unit === 'per_second'
                  ? t('modelNew.durationBilling')
                  : t('modelNew.perCallBilling')}
                <span>
                  {priceSummary.hasMultiple
                    ? `${t(`modelNew.unitSlash_${priceSummary.unit}`)} · ${t('modelNew.tierCount', { count: priceSummary.variantCount })}`
                    : t(`modelNew.unitSlash_${priceSummary.unit}`)}
                </span>
              </div>
              <div className={plazaCls.metricValue}>
                {formatPlazaPrice(priceSummary.amount, priceSummary.unit)}
                {priceSummary.hasMultiple && (
                  <span className={plazaCls.metricUnit}>{t('modelNew.priceFrom')}</span>
                )}
              </div>
            </>
          ) : priceSummary.kind === 'token' ? (
            <>
              <div className={plazaCls.metricLabel}>
                {priceSummary.output !== undefined
                  ? t('modelNew.priceInOut')
                  : t('modelNew.inputPrice')}
                <span>{t(`modelNew.unitSlash_${priceSummary.unit}`)}</span>
              </div>
              <div className={plazaCls.metricValue}>
                {priceSummary.input !== undefined
                  ? formatPlazaPrice(priceSummary.input, priceSummary.unit)
                  : '—'}
                {priceSummary.output !== undefined && (
                  <>
                    <span className={plazaCls.metricSep}>/</span>
                    {formatPlazaPrice(priceSummary.output, priceSummary.unit)}
                  </>
                )}
              </div>
            </>
          ) : (
            <>
              <div className={plazaCls.metricLabel}>{t('modelNew.inputPrice')}</div>
              <div className={plazaCls.metricValue}>—</div>
            </>
          )}
        </div>
      </div>

      <Flex align="center" justify="space-between" gap={8} className={plazaCls.cardFooter}>
        <Flex align="center" gap={5} wrap="nowrap" className={plazaCls.cardPills}>
          {visibleCapabilities.length > 0 ? (
            <>
              {visibleCapabilities.map(capability => (
                <span key={capability} className={plazaCls.capPill}>
                  {t(`modelNew.capabilityShort_${capability}`)}
                </span>
              ))}
              {extraCapabilities > 0 && <span className={plazaCls.capPill}>+{extraCapabilities}</span>}
            </>
          ) : arrowSummary ? (
            <span className={plazaCls.capPill}>{arrowSummary}</span>
          ) : null}
        </Flex>
        <span className={plazaCls.detailCue}>
          {t('modelNew.detailHint')}
          <RightOutlined style={{ fontSize: 10 }} />
        </span>
      </Flex>
    </Flex>
  );
};

export default ModelCard;
