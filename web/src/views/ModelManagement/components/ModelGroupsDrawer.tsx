/**
 * Drawer listing model groups and their ordered members.
 */

import {
  forwardRef,
  useImperativeHandle,
  useRef,
  useState,
} from 'react';
import { Button, Flex, Popconfirm, Tooltip } from 'antd';
import {
  ApartmentOutlined,
  DeleteOutlined,
  EditOutlined,
  PlusOutlined,
} from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import RbDrawer from '@/components/RbDrawer';
import { plazaCls } from '../plazaStyles';
import { formatTypeLabel, hasModelIcon } from '../plazaUtils';
import type {
  GroupModalRef,
  ModelGroup,
  ModelGroupMember,
  ModelGroupSaveInput,
  ModelGroupsDrawerRef,
} from '../plazaTypes';
import GroupModal from './GroupModal';
import ModelEmblem from './ModelEmblem';
import { CardListSkeleton } from './ModelCardSkeleton';

interface ModelGroupsDrawerProps {
  groups: ModelGroup[];
  candidates: ModelGroupMember[];
  loading?: boolean;
  onRefresh?: () => void;
  onDeleteGroup: (groupId: string) => void | Promise<void>;
  onSaveGroup: (input: ModelGroupSaveInput) => void | Promise<void>;
  /** `tenant.models:manage_group` gates create/edit/delete actions. */
  canManageGroups?: boolean;
}

const ModelGroupsDrawer = forwardRef<ModelGroupsDrawerRef, ModelGroupsDrawerProps>(({
  groups,
  candidates,
  loading = false,
  onRefresh,
  onDeleteGroup,
  onSaveGroup,
  canManageGroups = true,
}, ref) => {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const groupModalRef = useRef<GroupModalRef>(null);

  useImperativeHandle(ref, () => ({
    handleOpen: () => {
      setOpen(true);
      onRefresh?.();
    },
  }));

  return (
    <>
      <RbDrawer
        title={t('modelNew.modelGroups')}
        width={640}
        open={open}
        onClose={() => setOpen(false)}
        styles={{ body: { padding: '16px 24px 20px' } }}
      >
        <Flex align="center" justify="space-between" gap={16} className={plazaCls.drawerTopBar}>
          <Flex align="center" gap={8} className={plazaCls.drawerSummaryRow}>
            <span>
              <strong className={plazaCls.drawerSummaryStrong}>{groups.length}</strong>
              {' '}
              {t('modelNew.modelGroupUnit')}
            </span>
          </Flex>
          {canManageGroups && (
            <Button
              type="primary"
              icon={<PlusOutlined />}
              onClick={() => groupModalRef.current?.handleOpen()}
            >
              {t('modelNew.createModelGroup')}
            </Button>
          )}
        </Flex>

        <div className={plazaCls.drawerScroll}>
          {loading ? (
            <CardListSkeleton count={2} />
          ) : groups.length === 0 ? (
            <Flex
              vertical
              align="center"
              justify="center"
              gap={8}
              className={plazaCls.drawerEmpty}
            >
              <Flex
                align="center"
                justify="center"
                className={plazaCls.drawerEmptyIcon}
                aria-hidden="true"
              >
                <ApartmentOutlined />
              </Flex>
              <span className={plazaCls.drawerEmptyTitle}>{t('modelNew.noModelGroups')}</span>
              <span className={plazaCls.drawerEmptyDesc}>{t('modelNew.noModelGroupsDesc')}</span>
              {canManageGroups && (
                <Button
                  type="primary"
                  className="rb:mt-2!"
                  onClick={() => groupModalRef.current?.handleOpen()}
                >
                  + {t('modelNew.createModelGroup')}
                </Button>
              )}
            </Flex>
          ) : (
            <Flex vertical gap={16}>
              {groups.map(group => (
                <section key={group.id} className={plazaCls.connCard}>
                  <div className={plazaCls.connHeaderBlock}>
                    <Flex align="center" justify="space-between" gap={12}>
                      <Flex align="center" gap={8} className={plazaCls.connNameRow}>
                        <span className={plazaCls.connName} title={group.name}>{group.name}</span>
                        <span className={plazaCls.connModePill}>{formatTypeLabel(group.type, t)}</span>
                      </Flex>
                      {canManageGroups && (
                        <Flex align="center" gap={4} className={plazaCls.connActions}>
                          <Tooltip title={t('modelNew.editModelGroup')}>
                            <button
                              type="button"
                              className={`${plazaCls.connIconBtn} ${plazaCls.connIconBtnHover}`}
                              aria-label={t('modelNew.editModelGroup')}
                              onClick={() => groupModalRef.current?.handleOpen(group)}
                            >
                              <EditOutlined />
                            </button>
                          </Tooltip>
                          <Popconfirm
                            title={t('modelNew.deleteGroupTitle', { name: group.name })}
                            okText={t('common.delete')}
                            cancelText={t('common.cancel')}
                            onConfirm={() => onDeleteGroup(group.id)}
                          >
                            <span>
                              <Tooltip title={t('common.delete')}>
                                <button
                                  type="button"
                                  className={`${plazaCls.connIconBtn} ${plazaCls.connIconBtnDangerHover}`}
                                  aria-label={t('common.delete')}
                                >
                                  <DeleteOutlined />
                                </button>
                              </Tooltip>
                            </span>
                          </Popconfirm>
                        </Flex>
                      )}
                    </Flex>
                    <Flex align="center" justify="space-between" gap={16} className={plazaCls.connMetaRow}>
                      <span>{t('modelNew.strategySequential')}</span>
                      <Flex align="center" gap={8} className={plazaCls.connMetaCounts}>
                        <span>{t('modelNew.connectionModels', { count: group.members.length })}</span>
                      </Flex>
                    </Flex>
                  </div>

                  <div className={plazaCls.connModelList}>
                    {group.members.map((member, index) => (
                      <Flex key={member.id} align="center" gap={12} className={plazaCls.connModelRow}>
                        <span className={plazaCls.groupOrderBadge}>{index + 1}</span>
                        {hasModelIcon(member.logo, member.model_id || member.name, member.provider) && (
                          <ModelEmblem
                            type={member.type}
                            name={member.model_id || member.name}
                            logo={member.logo}
                            provider={member.provider}
                            size="sm"
                          />
                        )}
                        <div className={plazaCls.connModelInfo}>
                          <div className={plazaCls.connModelName} title={member.name}>{member.name}</div>
                          <div className={plazaCls.connModelId} title={member.model_id}>{member.model_id}</div>
                        </div>
                        <span
                          className={`${plazaCls.groupSourcePill} ${
                            member.source === 'official'
                              ? plazaCls.groupSourceOfficial
                              : plazaCls.groupSourceCustom
                          }`}
                        >
                          {member.source === 'custom'
                            ? member.connection_name || t('modelNew.groupSourceCustom')
                            : t('modelNew.groupSourceOfficial')}
                        </span>
                      </Flex>
                    ))}
                  </div>
                </section>
              ))}
            </Flex>
          )}
        </div>
      </RbDrawer>

      <GroupModal
        ref={groupModalRef}
        candidates={candidates}
        onSaveGroup={onSaveGroup}
      />
    </>
  );
});

ModelGroupsDrawer.displayName = 'ModelGroupsDrawer';

export default ModelGroupsDrawer;
