/**
 * Filterable model picker shown after fetching models from a connection.
 */

import { useMemo, useState } from 'react';
import clsx from 'clsx';
import { Checkbox, Flex, Input, Tooltip } from 'antd';
import { EditOutlined, SearchOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import { plazaCls } from '../plazaStyles';
import { formatTypeLabel, isCapabilityDeclared } from '../plazaUtils';
import type {
  DiscoveredModel,
  ModelProfile,
} from '../plazaTypes';
import ModelEmblem from './ModelEmblem';

interface ConnectionModelPickerProps {
  discovered: DiscoveredModel[];
  selectedIds: string[];
  selectedSet: Set<string>;
  isEdit: boolean;
  originalSet: Set<string>;
  profiles: Record<string, ModelProfile>;
  /** Connection provider used as icon fallback when a discovered model has no logo. */
  provider?: string;
  onToggle: (modelId: string) => void;
  onSelectAll: () => void;
  onClearAll: () => void;
  onEdit: (item: DiscoveredModel) => void;
}

const ConnectionModelPicker = ({
  discovered,
  selectedIds,
  selectedSet,
  isEdit,
  originalSet,
  profiles,
  provider,
  onToggle,
  onSelectAll,
  onClearAll,
  onEdit,
}: ConnectionModelPickerProps) => {
  const { t } = useTranslation();
  const [filterText, setFilterText] = useState('');

  const filteredModels = useMemo(() => {
    const keyword = filterText.trim().toLowerCase();
    if (!keyword) return discovered;
    return discovered.filter(item => (
      item.model_id.toLowerCase().includes(keyword) || item.name.toLowerCase().includes(keyword)
    ));
  }, [discovered, filterText]);

  return (
    <div className={plazaCls.modelPickerBox}>
      <Flex align="center" gap={10} className={plazaCls.modelPickerHead}>
        <Input
          size="small"
          allowClear
          prefix={<SearchOutlined className="rb:text-[#9CA3AF]" />}
          placeholder={t('modelNew.searchFetchedModels')}
          value={filterText}
          onChange={event => setFilterText(event.target.value)}
          className="rb:flex-1"
        />
        <Flex align="center" gap={8} className={plazaCls.modelPickerOps}>
          <span className={plazaCls.modelPickerCount}>
            {t('modelNew.selectedModelCount', { count: selectedIds.length })}
          </span>
          <button type="button" className={plazaCls.modelPickerLink} onClick={onSelectAll}>
            {t('modelNew.selectAll')}
          </button>
          <button type="button" className={plazaCls.modelPickerLink} onClick={onClearAll}>
            {t('modelNew.clearAll')}
          </button>
        </Flex>
      </Flex>
      <div className={plazaCls.modelPickerList}>
        {filteredModels.length === 0 ? (
          <div className={plazaCls.modelPickerEmpty}>{t('modelNew.noResult')}</div>
        ) : filteredModels.map((item) => {
          const lower = item.model_id.toLowerCase();
          const checked = selectedSet.has(lower);
          const isNew = isEdit && !originalSet.has(lower);
          const canEdit = !isEdit || isNew;
          const profile = profiles[lower];
          const title = profile?.name ?? item.name;
          const type = profile?.type ?? item.type;
          const declared = Boolean(profile && isCapabilityDeclared(profile));
          return (
            <Flex
              key={item.model_id}
              component="label"
              align="center"
              gap={10}
              className={plazaCls.modelPickerItem}
            >
              <Checkbox checked={checked} onChange={() => onToggle(item.model_id)} />
              <ModelEmblem type={type || ''} name={title || item.model_id} provider={provider} size="sm" />
              <div className={plazaCls.modelPickerInfo}>
                <Flex align="center" gap={6} className={plazaCls.modelPickerNameRow}>
                  <span className={plazaCls.modelPickerId}>{item.model_id}</span>
                  {isNew && (
                    <span className={plazaCls.modelPickerNew}>{t('modelNew.newDiscovered')}</span>
                  )}
                </Flex>
                {title && title !== item.model_id && (
                  <div className={plazaCls.modelPickerSub}>{title}</div>
                )}
              </div>
              {declared && (
                <span className={plazaCls.capabilitySetPill}>{t('modelNew.capabilityDeclared')}</span>
              )}
              {type && <span className={plazaCls.typePill}>{formatTypeLabel(type, t)}</span>}
              {canEdit && (
                <Tooltip title={t('modelNew.editModel')}>
                  <button
                    type="button"
                    className={clsx(
                      plazaCls.connIconBtn,
                      plazaCls.connIconBtnHover,
                      plazaCls.modelPickerEdit,
                    )}
                    aria-label={t('modelNew.editModel')}
                    onClick={(event) => {
                      event.preventDefault();
                      event.stopPropagation();
                      onEdit(item);
                    }}
                  >
                    <EditOutlined />
                  </button>
                </Tooltip>
              )}
            </Flex>
          );
        })}
      </div>
    </div>
  );
};

export default ConnectionModelPicker;
