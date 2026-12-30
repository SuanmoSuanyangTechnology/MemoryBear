/**
 * Drawer listing custom model connections and their models.
 */

import {
  forwardRef,
  useImperativeHandle,
  useRef,
  useState,
} from 'react';
import { Button, Flex, Popconfirm, Tooltip } from 'antd';
import {
  ApiOutlined,
  DeleteOutlined,
  EditOutlined,
  PlusOutlined,
} from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import RbDrawer from '@/components/RbDrawer';
import { plazaCls } from '../plazaStyles';
import {
  formatTypeLabel,
  isCapabilityDeclared,
  providerLabel,
} from '../plazaUtils';
import type {
  ConnectionModalRef,
  CustomModel,
  CustomModelsDrawerRef,
  EditModelModalRef,
  ModelConnection,
  ModelConnectionInput,
  ModelProfilePayload,
} from '../plazaTypes';
import ConnectionModal from './ConnectionModal';
import EditModelModal from './EditModelModal';
import ModelEmblem from './ModelEmblem';
import { CardListSkeleton } from './ModelCardSkeleton';

interface CustomModelsDrawerProps {
  connections: ModelConnection[];
  models: CustomModel[];
  loading?: boolean;
  onRefresh?: () => void;
  onDeleteConnection: (connectionId: string) => void;
  onDeleteModel: (modelId: string) => void;
  onSaveConnection: (input: ModelConnectionInput) => void | Promise<void>;
  onUpdateModel: (modelId: string, payload: ModelProfilePayload) => void | Promise<void>;
  canCreateConnection?: boolean;
  canEditConnection?: boolean;
  canDeleteConnection?: boolean;
  canEditModel?: boolean;
  canDeleteModel?: boolean;
  canFetchModels?: boolean;
}

const CustomModelsDrawer = forwardRef<CustomModelsDrawerRef, CustomModelsDrawerProps>(({
  connections,
  models,
  loading = false,
  onRefresh,
  onDeleteConnection,
  onDeleteModel,
  onSaveConnection,
  onUpdateModel,
  canCreateConnection = true,
  canEditConnection = true,
  canDeleteConnection = true,
  canEditModel = true,
  canDeleteModel = true,
  canFetchModels = true,
}, ref) => {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const connectionModalRef = useRef<ConnectionModalRef>(null);
  const editModelModalRef = useRef<EditModelModalRef>(null);

  useImperativeHandle(ref, () => ({
    handleOpen: (openNewConnection?: boolean) => {
      setOpen(true);
      onRefresh?.();
      if (openNewConnection) {
        connectionModalRef.current?.handleOpen();
      }
    },
  }));

  const handleSaveModel = (model: CustomModel, payload: ModelProfilePayload) => (
    onUpdateModel(model.id, payload)
  );

  return (
    <>
      <RbDrawer
        title={t('modelNew.myCustomModels')}
        width={640}
        open={open}
        onClose={() => setOpen(false)}
        styles={{ body: { padding: '16px 24px 20px' } }}
      >
        <Flex align="center" justify="space-between" gap={16} className={plazaCls.drawerTopBar}>
          <Flex align="center" gap={8} className={plazaCls.drawerSummaryRow}>
            <span>
              <strong className={plazaCls.drawerSummaryStrong}>{connections.length}</strong>
              {' '}
              {t('modelNew.customConnectionUnit')}
            </span>
            <span className={plazaCls.summaryDot} aria-hidden="true" />
            <span>
              <strong className={plazaCls.drawerSummaryStrong}>{models.length}</strong>
              {' '}
              {t('modelNew.customModelUnit')}
            </span>
          </Flex>
          {canCreateConnection && (
            <Button
              type="primary"
              icon={<PlusOutlined />}
              onClick={() => connectionModalRef.current?.handleOpen()}
            >
              {t('modelNew.newConnection')}
            </Button>
          )}
        </Flex>

        <div className={plazaCls.drawerScroll}>
          {loading ? (
            <CardListSkeleton count={2} />
          ) : connections.length === 0 ? (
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
                <ApiOutlined />
              </Flex>
              <span className={plazaCls.drawerEmptyTitle}>{t('modelNew.noCustomModels')}</span>
              <span className={plazaCls.drawerEmptyDesc}>{t('modelNew.noCustomModelsDesc')}</span>
              {canCreateConnection && (
                <Button
                  type="primary"
                  className="rb:mt-2!"
                  onClick={() => connectionModalRef.current?.handleOpen()}
                >
                  + {t('modelNew.newConnection')}
                </Button>
              )}
            </Flex>
          ) : (
            <Flex vertical gap={16}>
              {connections.map((connection) => {
                const connectionModels = models.filter(item => item.connection_id === connection.id);
                const hasKey = Boolean(connection.api_key_masked || (connection.key_count ?? 0) > 0);
                return (
                  <section key={connection.id} className={plazaCls.connCard}>
                    <div className={plazaCls.connHeaderBlock}>
                      <Flex align="center" justify="space-between" gap={12}>
                        <Flex align="center" gap={8} className={plazaCls.connNameRow}>
                          <span className={plazaCls.connName} title={connection.name}>{connection.name}</span>
                          <span className={plazaCls.connModePill}>{providerLabel(connection.provider, t)}</span>
                        </Flex>
                        <Flex align="center" gap={4} className={plazaCls.connActions}>
                          {canEditConnection && (
                            <Tooltip title={t('modelNew.editConnection')}>
                              <button
                                type="button"
                                className={`${plazaCls.connIconBtn} ${plazaCls.connIconBtnHover}`}
                                aria-label={t('modelNew.editConnection')}
                                onClick={() => connectionModalRef.current?.handleOpen(connection)}
                              >
                                <EditOutlined />
                              </button>
                            </Tooltip>
                          )}
                          {canDeleteConnection && (
                            <Popconfirm
                              title={t('modelNew.deleteConnectionTitle', { name: connection.name })}
                              description={t('modelNew.deleteConnectionDesc', { count: connectionModels.length })}
                              okText={t('common.delete')}
                              cancelText={t('common.cancel')}
                              onConfirm={() => onDeleteConnection(connection.id)}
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
                          )}
                        </Flex>
                      </Flex>
                      <Flex align="center" justify="space-between" gap={16} className={plazaCls.connMetaRow}>
                        <span
                          className={plazaCls.connUrl}
                          title={connection.api_base || t('modelNew.defaultApiBase')}
                        >
                          {connection.api_base || t('modelNew.defaultApiBase')}
                        </span>
                        <Flex align="center" gap={8} className={plazaCls.connMetaCounts}>
                          <Flex align="center" gap={5}>
                            {!hasKey && <span className={plazaCls.connWarnDot} aria-hidden="true" />}
                            <span className={hasKey ? plazaCls.connKeyMasked : plazaCls.drawerMetaWarn}>
                              {connection.api_key_masked || t('modelNew.noKeyConfigured')}
                            </span>
                          </Flex>
                          <span className={plazaCls.summaryDot} aria-hidden="true" />
                          <span>{t('modelNew.connectionModels', { count: connectionModels.length })}</span>
                        </Flex>
                      </Flex>
                    </div>

                    <div className={plazaCls.connModelList}>
                      {connectionModels.length === 0 ? (
                        <Flex align="center" justify="center" gap={6} className={plazaCls.connEmptyModels}>
                          <span>{t('modelNew.connectionNoModels')}</span>
                          {canEditConnection && (
                            <Button
                              type="link"
                              size="small"
                              className="rb:px-1!"
                              onClick={() => connectionModalRef.current?.handleOpen(connection)}
                            >
                              {t('modelNew.addModel')}
                            </Button>
                          )}
                        </Flex>
                      ) : connectionModels.map(model => (
                        <Flex key={model.id} align="center" gap={12} className={plazaCls.connModelRow}>
                          <ModelEmblem
                            type={model.type}
                            name={model.model_id || model.name}
                            logo={model.logo || undefined}
                            provider={model.provider}
                            size="sm"
                          />
                          <div className={plazaCls.connModelInfo}>
                            <div className={plazaCls.connModelName} title={model.name}>{model.name}</div>
                            <div className={plazaCls.connModelId} title={model.model_id}>{model.model_id}</div>
                          </div>
                          <Flex align="center" gap={6} className={plazaCls.connModelPills}>
                            <span className={model.type ? plazaCls.typePill : plazaCls.typePillUnset}>
                              {model.type ? formatTypeLabel(model.type, t) : t('modelNew.typeUnset')}
                            </span>
                            {!isCapabilityDeclared(model) && (
                              <span className={plazaCls.capabilityHintPill}>
                                {t('modelNew.capabilityUndeclared')}
                              </span>
                            )}
                          </Flex>
                          {canEditModel && (
                            <Tooltip title={t('modelNew.editModel')}>
                              <button
                                type="button"
                                className={`${plazaCls.connIconBtn} ${plazaCls.connIconBtnHover}`}
                                aria-label={t('modelNew.editModel')}
                                onClick={() => editModelModalRef.current?.handleOpen(model)}
                              >
                                <EditOutlined />
                              </button>
                            </Tooltip>
                          )}
                          {canDeleteModel && (
                            <Popconfirm
                              title={t('common.confirmDeleteDesc', { name: model.name })}
                              okText={t('common.delete')}
                              cancelText={t('common.cancel')}
                              onConfirm={() => onDeleteModel(model.id)}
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
                          )}
                        </Flex>
                      ))}
                    </div>
                  </section>
                );
              })}
            </Flex>
          )}
        </div>
      </RbDrawer>

      <ConnectionModal
        ref={connectionModalRef}
        models={models}
        onSaveConnection={onSaveConnection}
        canFetchModels={canFetchModels}
      />
      <EditModelModal ref={editModelModalRef} onSave={handleSaveModel} />
    </>
  );
});

CustomModelsDrawer.displayName = 'CustomModelsDrawer';

export default CustomModelsDrawer;
