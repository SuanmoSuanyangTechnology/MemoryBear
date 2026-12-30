/**
 * Legacy management shell: old `/models/model_plaza` plaza plus the shared
 * custom models and model groups drawers, keeping feature parity with the
 * private build when the private package is unavailable.
 */

import { useRef, type FC } from 'react';
import { Button, Flex } from 'antd';
import { ApartmentOutlined, AppstoreAddOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import { plazaCls } from '../plazaStyles';
import type {
  CustomModelsDrawerRef,
  ModelGroupsDrawerRef,
} from '../plazaTypes';
import useModelManagement from '../hooks/useModelManagement';
import { useModelPermissions } from '../hooks/useModelPermissions';
import CustomModelsDrawer from './CustomModelsDrawer';
import ModelGroupsDrawer from './ModelGroupsDrawer';
import LegacyModelSquare from './LegacyModelSquare';

export const LegacyModelManagement: FC = () => {
  const { t } = useTranslation();
  const {
    canViewCustomModels,
    canManageGroups,
    canCreateConnection,
    canEditConnection,
    canDeleteConnection,
    canEditModel,
    canDeleteModel,
    canFetchModels,
  } = useModelPermissions();
  const {
    connections,
    customModels,
    groups,
    groupCandidates,
    customLoading,
    groupsLoading,
    saveConnection,
    deleteConnection,
    deleteCustomModel,
    updateCustomModel,
    saveGroup,
    deleteGroup,
    refreshCustom,
    refreshGroupData,
  } = useModelManagement({
    canReadCustom: canViewCustomModels,
    canReadGroups: canManageGroups,
  });
  const customDrawerRef = useRef<CustomModelsDrawerRef>(null);
  const groupsDrawerRef = useRef<ModelGroupsDrawerRef>(null);

  return (
    <>
      <LegacyModelSquare
        actions={(
          <>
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
          </>
        )}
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

export default LegacyModelManagement;
