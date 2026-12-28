/**
 * Table (list) view for platform models.
 */

import clsx from 'clsx';
import { Flex } from 'antd';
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

interface ModelTableProps {
  models: PlazaModel[];
  pending: PendingAction | null;
  pendingId: string | null;
  onAdd: (model: PlazaModel) => void;
  onRemove: (model: PlazaModel) => void;
  onOpen: (model: PlazaModel) => void;
  canManage?: boolean;
}

const ModelTable = ({
  models,
  pendingId,
  pending,
  onAdd,
  onRemove,
  onOpen,
  canManage = true,
}: ModelTableProps) => {
  const { t } = useTranslation();

  return (
    <div className={plazaCls.tableCard}>
      <table className={plazaCls.table}>
        <thead>
          <tr>
            <th className={plazaCls.th}>{t('modelNew.colModel')}</th>
            <th className={plazaCls.th}>{t('modelNew.type')}</th>
            <th className={plazaCls.th}>{t('modelNew.colSpecs')}</th>
            <th className={plazaCls.th}>{t('modelNew.colPricing')}</th>
            <th className={plazaCls.th}>{t('modelNew.colCapabilities')}</th>
            <th className={clsx(plazaCls.th, plazaCls.tableActionCell)}>{t('modelNew.colAction')}</th>
          </tr>
        </thead>
        <tbody>
          {models.map((model, index) => {
            const capabilities = CAPABILITY_ORDER.filter(capability => model.capability?.includes(capability));
            const modalityArrow = formatModalityArrow(model.input_modalities, model.output_modalities, t) || '—';
            const lastRow = index === models.length - 1;
            const priceSummary = summarizePlazaPrice(model.price);

            return (
              <tr key={model.id} className={plazaCls.tr} onClick={() => onOpen(model)}>
                <td className={clsx(plazaCls.td, lastRow && 'rb:border-b-0')}>
                  <Flex align="center" gap={11} className={plazaCls.tableModelCell}>
                    <ModelEmblem type={model.type} name={model.name} logo={model.logo} provider={model.provider} size="sm" />
                    <div className={plazaCls.tableModelText}>
                      <Flex align="center" gap={6} className={plazaCls.cardTitleRow}>
                        <span className={plazaCls.cardName}>{model.name}</span>
                        {model.is_official && (
                          <span className={plazaCls.officialBadge}>{t('modelNew.official')}</span>
                        )}
                      </Flex>
                      <div className={plazaCls.tableModelDesc} title={model.description}>
                        {model.description}
                      </div>
                    </div>
                  </Flex>
                </td>
                <td className={clsx(plazaCls.td, lastRow && 'rb:border-b-0')}>
                  <span className={plazaCls.cardTypeLabel}>{formatTypeLabel(model.type, t)}</span>
                </td>
                <td className={clsx(plazaCls.td, plazaCls.tableNumeric, lastRow && 'rb:border-b-0')}>
                  <span>{formatTokens(model.context_window)}</span>
                  {model.max_output_tokens ? (
                    <>
                      <span className={plazaCls.metricSep}>/</span>
                      <span>{formatTokens(model.max_output_tokens)}</span>
                    </>
                  ) : null}
                </td>
                <td className={clsx(plazaCls.td, plazaCls.tableNumeric, lastRow && 'rb:border-b-0')}>
                  {priceSummary.kind === 'multimodal' ? (
                    <>
                      <span>{t('modelNew.priceDimensions', { count: priceSummary.dimensionCount })}</span>
                      <span className={plazaCls.metricUnit}>{` ${t('modelNew.multimodalPricing')}`}</span>
                    </>
                  ) : priceSummary.kind === 'tier' ? (
                    <>
                      <span>
                        {priceSummary.input !== undefined
                          ? formatPlazaPrice(priceSummary.input, priceSummary.unit)
                          : '—'}
                      </span>
                      {priceSummary.output !== undefined && (
                        <>
                          <span className={plazaCls.metricSep}>/</span>
                          <span>{formatPlazaPrice(priceSummary.output, priceSummary.unit)}</span>
                        </>
                      )}
                      <span className={plazaCls.metricUnit}>
                        {`${t(`modelNew.unitSlash_${priceSummary.unit}`)} ${t('modelNew.priceFrom')} · ${t('modelNew.tierCount', { count: priceSummary.tierCount })}`}
                      </span>
                    </>
                  ) : priceSummary.kind === 'fixed' ? (
                    <>
                      <span>{formatPlazaPrice(priceSummary.amount, priceSummary.unit)}</span>
                      <span className={plazaCls.metricUnit}>
                        {priceSummary.hasMultiple
                          ? `${t(`modelNew.unitSlash_${priceSummary.unit}`)} ${t('modelNew.priceFrom')} · ${t('modelNew.tierCount', { count: priceSummary.variantCount })}`
                          : t(`modelNew.unitSlash_${priceSummary.unit}`)}
                      </span>
                    </>
                  ) : priceSummary.kind === 'token' ? (
                    <>
                      <span>
                        {priceSummary.input !== undefined
                          ? formatPlazaPrice(priceSummary.input, priceSummary.unit)
                          : '—'}
                      </span>
                      {priceSummary.output !== undefined && (
                        <>
                          <span className={plazaCls.metricSep}>/</span>
                          <span>{formatPlazaPrice(priceSummary.output, priceSummary.unit)}</span>
                        </>
                      )}
                      <span className={plazaCls.metricUnit}>{t(`modelNew.unitSlash_${priceSummary.unit}`)}</span>
                    </>
                  ) : (
                    <span>—</span>
                  )}
                </td>
                <td className={clsx(plazaCls.td, lastRow && 'rb:border-b-0')}>
                  <Flex align="center" wrap gap={4}>
                    {capabilities.length > 0 ? (
                      capabilities.map(capability => (
                        <span key={capability} className={plazaCls.capPill}>
                          {t(`modelNew.capabilityShort_${capability}`)}
                        </span>
                      ))
                    ) : (
                      <span className={plazaCls.capPill}>{modalityArrow}</span>
                    )}
                  </Flex>
                </td>
                <td className={clsx(plazaCls.td, plazaCls.tableActionCell, lastRow && 'rb:border-b-0')}>
                  <ModelAction
                    model={model}
                    pending={pendingId === model.id ? pending : null}
                    onAdd={onAdd}
                    onRemove={onRemove}
                    placement="left"
                    canManage={canManage}
                  />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
};

export default ModelTable;
