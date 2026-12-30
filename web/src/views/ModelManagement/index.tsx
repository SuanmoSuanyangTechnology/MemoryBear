/**
 * Model Management page — platform model plaza with type filters,
 * card/list views, model detail drawer, custom models and model groups.
 */

import { useMemo, useRef, useState, type FC } from 'react';
import clsx from 'clsx';
import { Button, Flex, Tooltip } from 'antd';
import {
  ApartmentOutlined,
  AppstoreAddOutlined,
  AppstoreOutlined,
  BarsOutlined,
} from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import PageScrollList, { type PageScrollListRef } from '@/components/PageScrollList';
import PageEmpty from '@/components/Empty/PageEmpty';
import SearchInput from '@/components/SearchInput';
import { isPrivateAvailable } from '@/utils/private';

import type { PlazaListData, PlazaModelItem } from './types';
import { MODEL_TYPES } from './plazaConstants';
import { plazaCls } from './plazaStyles';
import { formatTypeLabel } from './plazaUtils';
import type {
  CustomModelsDrawerRef,
  ModelDetailDrawerRef,
  ModelGroupsDrawerRef,
  PlazaModel,
} from './plazaTypes';
import useModelManagement from './hooks/useModelManagement';
import { useModelPermissions } from './hooks/useModelPermissions';
import { mapPlazaItems } from './hooks/modelMapping';
import ModelCard from './components/ModelCard';
import ModelDetailDrawer from './components/ModelDetailDrawer';
import ModelTable from './components/ModelTable';
import ModelTypeIcon from './components/ModelTypeIcon';
import CustomModelsDrawer from './components/CustomModelsDrawer';
import ModelGroupsDrawer from './components/ModelGroupsDrawer';
import LegacyModelManagement from './components/LegacyModelManagement';
import { ModelCardSkeletonGrid } from './components/ModelCardSkeleton';

const ModelManagement: FC = () => {
  if (!isPrivateAvailable) {
    return <LegacyModelManagement />;
  }
  return <PrivateModelManagement />;
};

const PrivateModelManagement: FC = () => {
  const { t } = useTranslation();
  const [keyword, setKeyword] = useState('');
  const [searchSeed, setSearchSeed] = useState(0);
  const [typeFilter, setTypeFilter] = useState('all');
  const [onlyAdded, setOnlyAdded] = useState(false);
  const [view, setView] = useState<'grid' | 'list'>('grid');

  const {
    canAddModel,
    canViewCustomModels,
    canManageGroups,
    canCreateConnection,
    canEditConnection,
    canDeleteConnection,
    canEditModel,
    canDeleteModel,
    canFetchModels,
    canReadModelConfigs,
  } = useModelPermissions();

  const {
    modelConfigs,
    connections,
    customModels,
    groups,
    groupCandidates,
    pending,
    customLoading,
    groupsLoading,
    addModel,
    removeModel,
    saveConnection,
    deleteConnection,
    deleteCustomModel,
    updateCustomModel,
    saveGroup,
    deleteGroup,
    refreshCustom,
    refreshGroupData,
  } = useModelManagement({
    canReadCustom: canReadModelConfigs,
    canReadGroups: canManageGroups,
  });

  const detailDrawerRef = useRef<ModelDetailDrawerRef>(null);
  const customDrawerRef = useRef<CustomModelsDrawerRef>(null);
  const groupsDrawerRef = useRef<ModelGroupsDrawerRef>(null);
  const plazaListRef = useRef<PageScrollListRef>(null);

  const [rawPlazaItems, setRawPlazaItems] = useState<PlazaModelItem[]>([]);
  const [typeCounts, setTypeCounts] = useState<Record<string, number>>({});
  const [totalCount, setTotalCount] = useState(0);
  const [addedCount, setAddedCount] = useState(0);

  const plazaModels = useMemo(
    () => mapPlazaItems(rawPlazaItems, modelConfigs),
    [rawPlazaItems, modelConfigs],
  );

  const plazaQuery = useMemo<Record<string, unknown>>(() => ({
    ...(keyword ? { keyword } : {}),
    ...(typeFilter !== 'all' ? { type: typeFilter } : {}),
    ...(onlyAdded ? { only_added: true } : {}),
  }), [keyword, typeFilter, onlyAdded]);

  const handlePlazaLoad = (res: PlazaListData) => {
    setTypeCounts(res.type_counts ?? { all: res.items?.length ?? 0 });
    setTotalCount(
      typeof res.total_count === 'number'
        ? res.total_count
        : (res.page?.total ?? res.items?.length ?? 0),
    );
    setAddedCount(typeof res.added_count === 'number' ? res.added_count : 0);
  };

  const refreshPlaza = () => {
    plazaListRef.current?.refresh();
  };

  const handleAddModel = (model: PlazaModel): Promise<boolean> => (
    addModel(model).then((changed) => {
      if (changed) refreshPlaza();
      return changed;
    })
  );

  const handleRemoveModel = (model: PlazaModel): Promise<boolean> => (
    removeModel(model).then((changed) => {
      if (changed) refreshPlaza();
      return changed;
    })
  );

  const typeRail = useMemo(() => ([
    { key: 'all', label: t('common.all'), count: typeCounts?.all ?? 0 },
    ...MODEL_TYPES.map(type => ({
      key: type,
      label: formatTypeLabel(type, t),
      count: typeCounts?.[type] ?? 0,
    })),
  ]), [typeCounts, t]);

  const hasFilters = Boolean(keyword || typeFilter !== 'all' || onlyAdded);

  const resetFilters = () => {
    setKeyword('');
    setSearchSeed(value => value + 1);
    setTypeFilter('all');
    setOnlyAdded(false);
  };

  const handleOpenDetail = (modelId: string) => {
    detailDrawerRef.current?.handleOpen(modelId);
  };

  return (
    <>
      <Flex component="section" vertical className={plazaCls.plaza} aria-label={t('modelNew.square')}>
        <Flex
          component="header"
          align="center"
          justify="space-between"
          wrap
          gap={16}
          className={plazaCls.header}
        >
          <Flex align="baseline" wrap gap={12} className={plazaCls.titleGroup}>
            <h1 className={plazaCls.title}>{t('modelNew.square')}</h1>
            <Flex component="span" align="center" gap={8} className={plazaCls.summary}>
              <span>
                <strong className={plazaCls.summaryStrong}>{totalCount}</strong>
                {' '}
                {t('modelNew.plazaTotalUnit')}
              </span>
              <span className={plazaCls.summaryDot} aria-hidden="true" />
              <span>
                {t('modelNew.plazaAddedPrefix')}
                {' '}
                <strong className={plazaCls.summaryStrong}>{addedCount}</strong>
                {' '}
                {t('modelNew.plazaAddedSuffix')}
              </span>
            </Flex>
          </Flex>

          <Flex wrap gap={10} align="center" className={plazaCls.headerActions}>
            <SearchInput
              key={searchSeed}
              maxLength={50}
              variant="outlined"
              defaultValue=""
              immediateClear
              placeholder={t('modelNew.squareSearchPlaceholder')}
              onSearch={(value) => setKeyword(value.trim())}
              className="rb:w-60!"
            />

            {canViewCustomModels && (
              <Button
                type="default"
                className={plazaCls.headerBtn}
                onClick={() => customDrawerRef.current?.handleOpen()}
              >
                <Flex component="span" align="center" gap={6} className={plazaCls.headerBtnContent}>
                  <AppstoreAddOutlined />
                  <span>{t('modelNew.customModels')}</span>
                  {customModels.length > 0 && (
                    <span className={plazaCls.customBadge}>{customModels.length}</span>
                  )}
                </Flex>
              </Button>
            )}

            {canManageGroups && (
              <Button
                type="default"
                className={plazaCls.headerBtn}
                onClick={() => groupsDrawerRef.current?.handleOpen()}
              >
                <Flex component="span" align="center" gap={6} className={plazaCls.headerBtnContent}>
                  <ApartmentOutlined />
                  <span>{t('modelNew.modelGroups')}</span>
                  {groups.length > 0 && (
                    <span className={plazaCls.customBadge}>{groups.length}</span>
                  )}
                </Flex>
              </Button>
            )}

            <Flex align="center" gap={2} className={plazaCls.viewSwitch} role="group" aria-label={t('modelNew.viewMode')}>
              <Tooltip title={t('modelNew.cardView')}>
                <button
                  type="button"
                  aria-label={t('modelNew.cardView')}
                  aria-pressed={view === 'grid'}
                  className={clsx(
                    plazaCls.viewBtn,
                    view === 'grid' ? plazaCls.viewBtnActive : plazaCls.viewBtnIdle,
                  )}
                  onClick={() => setView('grid')}
                >
                  <AppstoreOutlined />
                </button>
              </Tooltip>
              <Tooltip title={t('modelNew.listView')}>
                <button
                  type="button"
                  aria-label={t('modelNew.listView')}
                  aria-pressed={view === 'list'}
                  className={clsx(
                    plazaCls.viewBtn,
                    view === 'list' ? plazaCls.viewBtnActive : plazaCls.viewBtnIdle,
                  )}
                  onClick={() => setView('list')}
                >
                  <BarsOutlined />
                </button>
              </Tooltip>
            </Flex>
          </Flex>
        </Flex>

        <Flex align="stretch" gap={16} className={plazaCls.body}>
          <aside className={plazaCls.sidebar} aria-label={t('modelNew.type')}>
            <div className={plazaCls.sidebarPanel}>
              <div className={plazaCls.railHeading}>{t('modelNew.type')}</div>
              <Flex component="nav" vertical gap={2} className={plazaCls.railNav}>
                {typeRail.map((item) => {
                  const active = typeFilter === item.key;
                  return (
                    <button
                      key={item.key}
                      type="button"
                      aria-pressed={active}
                      className={clsx(
                        plazaCls.railItem,
                        active ? plazaCls.railItemActive : plazaCls.railItemIdle,
                      )}
                      onClick={() => setTypeFilter(item.key)}
                    >
                      <Flex component="span" align="center" gap={8} className="rb:w-full!">
                        <Flex
                          component="span"
                          align="center"
                          justify="center"
                          className={plazaCls.railIcon}
                        >
                          <ModelTypeIcon type={item.key} />
                        </Flex>
                        <span className={plazaCls.railLabel}>{item.label}</span>
                        <span
                          className={clsx(
                            plazaCls.railCount,
                            active ? plazaCls.railCountActive : plazaCls.railCountIdle,
                          )}
                        >
                          {item.count}
                        </span>
                      </Flex>
                    </button>
                  );
                })}
              </Flex>
              <div className={plazaCls.railDivider} />
              <button
                type="button"
                aria-pressed={onlyAdded}
                className={clsx(
                  plazaCls.railItem,
                  onlyAdded ? plazaCls.railItemActive : plazaCls.railItemIdle,
                )}
                onClick={() => setOnlyAdded(value => !value)}
              >
                <Flex component="span" align="center" gap={8} className="rb:w-full!">
                  <Flex
                    component="span"
                    align="center"
                    justify="center"
                    className={plazaCls.railIcon}
                  >
                    <span
                      className={clsx(
                        plazaCls.addedDot,
                        onlyAdded ? plazaCls.addedDotActive : plazaCls.addedDotIdle,
                      )}
                      aria-hidden="true"
                    />
                  </Flex>
                  <span className={plazaCls.railLabel}>{t('modelNew.onlyAdded')}</span>
                  <span
                    className={clsx(
                      plazaCls.railCount,
                      onlyAdded ? plazaCls.railCountActive : plazaCls.railCountIdle,
                    )}
                  >
                    {addedCount}
                  </span>
                </Flex>
              </button>
            </div>
          </aside>

          <div className={plazaCls.main}>
            <PageScrollList<PlazaModelItem>
              ref={plazaListRef}
              url="/models/plaza"
              query={plazaQuery}
              heightClass="rb:h-full!"
              onLoad={(res) => handlePlazaLoad(res as PlazaListData)}
              onItemsChange={setRawPlazaItems}
              pageLoading={view === 'grid' ? <ModelCardSkeletonGrid count={8} /> : undefined}
              empty={(
                <Flex
                  component="div"
                  vertical
                  align="center"
                  justify="center"
                  className="rb:h-full!"
                >
                  <PageEmpty size={[200, 170]} fullHeight={false} />
                  <Flex align="center" gap={8} className={plazaCls.emptyActions}>
                    {hasFilters && (
                      <Button onClick={resetFilters}>{t('modelNew.resetFilters')}</Button>
                    )}
                    {canCreateConnection && (
                      <Button type="primary" onClick={() => customDrawerRef.current?.handleOpen(true)}>
                        + {t('modelNew.newConnection')}
                      </Button>
                    )}
                  </Flex>
                </Flex>
              )}
              renderItems={(items) => {
                const mappedModels = mapPlazaItems(items, modelConfigs);
                return view === 'grid' ? (
                  <div className={plazaCls.grid}>
                    {mappedModels.map(model => (
                      <ModelCard
                        key={model.id}
                        model={model}
                        pending={pending?.id === model.id ? pending.action : null}
                        onAdd={handleAddModel}
                        onRemove={handleRemoveModel}
                        onOpen={item => handleOpenDetail(item.id)}
                        canManage={canAddModel}
                      />
                    ))}
                  </div>
                ) : (
                  <ModelTable
                    models={mappedModels}
                    pending={pending?.action ?? null}
                    pendingId={pending?.id ?? null}
                    onAdd={handleAddModel}
                    onRemove={handleRemoveModel}
                    onOpen={item => handleOpenDetail(item.id)}
                    canManage={canAddModel}
                  />
                );
              }}
            />
          </div>
        </Flex>
      </Flex>

      <ModelDetailDrawer
        ref={detailDrawerRef}
        models={plazaModels}
        pending={pending}
        onAdd={handleAddModel}
        onRemove={handleRemoveModel}
        canManage={canAddModel}
      />
      {canViewCustomModels && (
        <CustomModelsDrawer
          ref={customDrawerRef}
          connections={connections}
          models={customModels}
          loading={customLoading}
          onRefresh={refreshCustom}
          onDeleteConnection={deleteConnection}
          onDeleteModel={deleteCustomModel}
          onSaveConnection={saveConnection}
          onUpdateModel={updateCustomModel}
          canCreateConnection={canCreateConnection}
          canEditConnection={canEditConnection}
          canDeleteConnection={canDeleteConnection}
          canEditModel={canEditModel}
          canDeleteModel={canDeleteModel}
          canFetchModels={canFetchModels}
        />
      )}
      {canManageGroups && (
        <ModelGroupsDrawer
          ref={groupsDrawerRef}
          groups={groups}
          candidates={groupCandidates}
          loading={groupsLoading}
          onRefresh={refreshGroupData}
          onDeleteGroup={deleteGroup}
          onSaveGroup={saveGroup}
          canManageGroups={canManageGroups}
        />
      )}
    </>
  );
};

export default ModelManagement;
