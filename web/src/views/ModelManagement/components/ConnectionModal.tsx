/**
 * Modal for creating / editing a model connection (base URL, protocol, key and models).
 */

import { forwardRef, useEffect, useImperativeHandle, useMemo, useRef, useState } from 'react';
import clsx from 'clsx';
import { App, Button, Flex, Form, Input } from 'antd';
import { InfoCircleOutlined, SyncOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import RbModal from '@/components/RbModal';
import { discoverCustomModels } from '@/api/modelManagement';
import { PROTOCOLS } from '../plazaConstants';
import { plazaCls } from '../plazaStyles';
import {
  parseModelIds,
  providerLabel,
} from '../plazaUtils';
import type {
  ConnectionModalRef,
  CustomModel,
  DiscoveredModel,
  EditModelModalRef,
  ModelConnection,
  ModelConnectionInput,
  ModelProfile,
  ModelProfilePayload,
} from '../plazaTypes';
import ConnectionModelPicker from './ConnectionModelPicker';
import EditModelModal from './EditModelModal';
import { stringRegExp } from '@/utils/validator';

interface ConnectionFormValues {
  name?: string;
  provider?: string;
  api_base?: string;
  credential?: { api_key?: string };
}

interface ConnectionModalProps {
  models: CustomModel[];
  onSaveConnection: (input: ModelConnectionInput) => void | Promise<void>;
  /** `tenant.models:fetch_models` gates the remote model discovery button. */
  canFetchModels?: boolean;
}

const ConnectionModal = forwardRef<ConnectionModalRef, ConnectionModalProps>(({
  models,
  onSaveConnection,
  canFetchModels = true,
}, ref) => {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const [open, setOpen] = useState(false);
  const [connection, setConnection] = useState<ModelConnection | null>(null);
  const [isEdit, setIsEdit] = useState(false);
  const [saving, setSaving] = useState(false);
  const [hideCredential, setHideCredential] = useState(false);
  const [modelsText, setModelsText] = useState('');
  const [discovered, setDiscovered] = useState<DiscoveredModel[]>([]);
  const [pickerVisible, setPickerVisible] = useState(false);
  const [fetching, setFetching] = useState(false);
  const [fetchFailed, setFetchFailed] = useState(false);
  const [profiles, setProfiles] = useState<Record<string, ModelProfile>>({});
  const draftEditRef = useRef<EditModelModalRef>(null);
  const [form] = Form.useForm<ConnectionFormValues>();
  const providerValue = Form.useWatch('provider', form) || 'openai';

  useEffect(() => {
    if (!open) return;
    form.resetFields();
    form.setFieldsValue({
      provider: connection?.protocol || connection?.provider || 'openai',
      ...(connection ? { name: connection.name, api_base: connection.api_base ?? '' } : {}),
    });
  }, [open, connection, form]);

  const connectionModels = useMemo(
    () => (connection ? models.filter(item => item.connection_id === connection.id) : []),
    [connection, models],
  );

  const parsedModels = useMemo(() => parseModelIds(modelsText), [modelsText]);
  const parsedSet = useMemo(
    () => new Set(parsedModels.map(item => item.toLowerCase())),
    [parsedModels],
  );
  const originalSet = useMemo(
    () => new Set(connectionModels.map(item => item.model_id.trim().toLowerCase())),
    [connectionModels],
  );

  const handleClose = () => {
    setOpen(false);
    setConnection(null);
    setIsEdit(false);
    setSaving(false);
    setFetching(false);
    setDiscovered([]);
    setPickerVisible(false);
    setFetchFailed(false);
    setProfiles({});
    setHideCredential(false);
    setModelsText('');
    form.resetFields();
    draftEditRef.current?.handleClose();
  };

  useImperativeHandle(ref, () => ({
    handleOpen: (next?: ModelConnection | null) => {
      const conn = next ?? null;
      const connModels = conn ? models.filter(item => item.connection_id === conn.id) : [];
      setConnection(conn);
      setIsEdit(Boolean(conn));
      setHideCredential(Boolean(conn && !conn.api_key_masked));
      setDiscovered([]);
      setProfiles({});
      setPickerVisible(false);
      setFetchFailed(false);
      setModelsText(connModels.map(item => item.model_id).join(', '));
      setSaving(false);
      setFetching(false);
      setOpen(true);
    },
    handleClose,
  }));

  const protocolPlaceholder = PROTOCOLS.find(item => item.value === providerValue)?.placeholder
    || 'https://api.openai.com/v1';

  const handleReplaceKey = () => {
    if (hideCredential) {
      form.setFieldValue(['credential', 'api_key'], undefined);
      setHideCredential(false);
    } else {
      setHideCredential(true);
    }
  };

  const handleFetchModels = () => {
    const apiBase = String(form.getFieldValue('api_base') || '').trim();
    const apiKey = String(form.getFieldValue(['credential', 'api_key']) || '').trim();
    const hasKey = Boolean(apiKey || (isEdit && connection?.api_key_masked && !hideCredential));
    if (!apiBase) {
      message.warning(t('modelNew.fetchModelsNeedBase'));
      return;
    }
    if (!hasKey) {
      message.warning(t('modelNew.fetchModelsNeedKey'));
      return;
    }

    setFetching(true);
    discoverCustomModels({
      protocol: providerValue || 'openai',
      api_base: apiBase,
      ...(apiKey ? { api_key: apiKey } : {}),
      ...(isEdit && connection ? { connection_id: connection.id } : {}),
    })
      .then((res) => {
        const items = (res?.models ?? []).map(item => ({
          model_id: item.upstream_model_id,
          name: item.upstream_name || item.upstream_model_id,
        }));
        if (items.length === 0) {
          setDiscovered([]);
          setPickerVisible(false);
          setFetchFailed(true);
          return;
        }
        setFetchFailed(false);
        setDiscovered(items);
        setPickerVisible(true);
        if (!isEdit && parsedModels.length === 0) {
          setModelsText(items.map(item => item.model_id).join(', '));
        }
      })
      .catch(() => {
        setDiscovered([]);
        setPickerVisible(false);
        setFetchFailed(true);
      })
      .finally(() => setFetching(false));
  };

  const toggleModelId = (modelId: string) => {
    const lower = modelId.toLowerCase();
    const next = parsedSet.has(lower)
      ? parsedModels.filter(item => item.toLowerCase() !== lower)
      : [...parsedModels, modelId];
    setModelsText(next.join(', '));
  };

  const handleSelectAll = () => {
    const next = [...parsedModels];
    const seen = new Set(next.map(item => item.toLowerCase()));
    discovered.forEach((item) => {
      const lower = item.model_id.toLowerCase();
      if (seen.has(lower)) return;
      seen.add(lower);
      next.push(item.model_id);
    });
    setModelsText(next.join(', '));
  };

  const handleOpenDraftEdit = (item: DiscoveredModel) => {
    const lower = item.model_id.trim().toLowerCase();
    const current = profiles[lower];
    const draft: CustomModel = {
      id: `pending-${lower}`,
      name: current?.name ?? item.name ?? item.model_id,
      model_id: item.model_id,
      type: current?.type ?? item.type ?? '',
      provider: connection?.provider ?? providerValue,
      connection_id: connection?.id ?? '',
      logo: '',
      description: '',
      capability: current?.capability ?? [],
      input_modalities: current?.input_modalities ?? [],
      output_modalities: current?.output_modalities ?? [],
    };
    draftEditRef.current?.handleOpen(draft);
  };

  const handleDraftSave = (draftModel: CustomModel, payload: ModelProfilePayload) => {
    const key = draftModel.model_id.trim().toLowerCase();
    setProfiles(prev => ({
      ...prev,
      [key]: {
        name: payload.name,
        type: payload.type,
        input_modalities: payload.input_modalities,
        output_modalities: payload.output_modalities,
        capability: payload.capability,
      },
    }));
    message.success(t('modelNew.modelProfileApplied'));
  };

  const handleSave = () => {
    form.validateFields()
      .then((values) => {
        setSaving(true);
        const apiKey = values.credential?.api_key?.trim();
        const provider = values.provider || 'openai';
        const existingByLower = new Map(
          connectionModels.map(item => [item.model_id.trim().toLowerCase(), item]),
        );
        const builtModels: CustomModel[] = parsedModels.map((rawId) => {
          const lower = rawId.toLowerCase();
          const original = existingByLower.get(lower);
          const profile = profiles[lower];
          const base: CustomModel = original
            ? { ...original }
            : {
              id: '',
              name: rawId,
              model_id: rawId,
              type: '',
              provider,
              connection_id: connection?.id ?? '',
              logo: '',
              description: '',
              capability: [],
              input_modalities: [],
              output_modalities: [],
            };
          const next: CustomModel = {
            ...base,
            model_id: original ? original.model_id : rawId,
          };
          if (profile) {
            next.name = profile.name;
            next.type = profile.type;
            next.input_modalities = profile.input_modalities;
            next.output_modalities = profile.output_modalities;
            next.capability = profile.capability;
          }
          return next;
        });
        const input: ModelConnectionInput = {
          id: connection?.id,
          name: String(values.name || '').trim(),
          provider,
          api_base: String(values.api_base || ''),
          api_key: apiKey || undefined,
          models: builtModels,
        };
        return Promise.resolve(onSaveConnection(input))
          .then(() => {
            message.success(t(isEdit ? 'modelNew.connectionUpdated' : 'modelNew.connectionCreated'));
            handleClose();
          })
          .catch(() => setSaving(false));
      })
      .catch(() => {});
  };

  return (
    <>
      <RbModal
        title={t(isEdit ? 'modelNew.editConnection' : 'modelNew.newConnection')}
        open={open}
        onCancel={handleClose}
        width={560}
        footer={[
          <Button key="cancel" onClick={handleClose}>{t('common.cancel')}</Button>,
          <Button key="confirm" type="primary" loading={saving} onClick={handleSave}>{t('common.save')}</Button>,
        ]}
      >
        <Form form={form} layout="vertical" onValuesChange={() => setFetchFailed(false)}>
          <Form.Item
            name="name"
            label={t('modelNew.connectionName')}
            rules={[
              { required: true, message: t('common.inputPlaceholder', { title: t('modelNew.connectionName') }) },
              { max: 50 },
              { pattern: stringRegExp, message: t('common.nameInvalid') },
            ]}
          >
            <Input placeholder={t('modelNew.connectionNamePlaceholder')} />
          </Form.Item>

          <Form.Item label={t('modelNew.api_base')} required>
            <Form.Item name="provider" noStyle>
              <Flex
                wrap
                gap={4}
                className={plazaCls.protocolSegmented}
                role="radiogroup"
                aria-label={t('modelNew.apiProtocol')}
              >
                {PROTOCOLS.map((protocol) => {
                  const active = providerValue === protocol.value;
                  return (
                    <button
                      key={protocol.value}
                      type="button"
                      role="radio"
                      aria-checked={active}
                      disabled={isEdit}
                      className={clsx(
                        plazaCls.protocolOption,
                        active ? plazaCls.protocolOptionActive : plazaCls.protocolOptionIdle,
                      )}
                      onClick={() => {
                        form.setFieldValue('provider', protocol.value);
                        setDiscovered([]);
                        setPickerVisible(false);
                        setFetchFailed(false);
                      }}
                    >
                      {providerLabel(protocol.value, t)}
                    </button>
                  );
                })}
              </Flex>
            </Form.Item>
            <Form.Item
              name="api_base"
              className="rb:mt-2! rb:mb-0!"
              rules={[
                ...(!isEdit || connection?.api_base
                  ? [{ required: true, message: t('common.inputPlaceholder', { title: t('modelNew.api_base') }) }]
                  : []),
                { type: 'url', message: t('modelNew.apiBaseRequiredTip') },
              ]}
            >
              <Input autoComplete="off" placeholder={protocolPlaceholder} />
            </Form.Item>
          </Form.Item>

          {isEdit && connection?.api_key_masked && !hideCredential ? (
            <Form.Item label={t('modelNew.api_key')}>
              <Flex align="center" justify="space-between" gap={12} className={plazaCls.maskedKeyRow}>
                <span className={plazaCls.maskedKeyValue}>{connection.api_key_masked}</span>
                <Button size="small" onClick={handleReplaceKey}>{t('modelNew.replaceKey')}</Button>
              </Flex>
            </Form.Item>
          ) : isEdit ? (
            <Form.Item label={t('modelNew.api_key')} required>
              <Flex align="flex-start" gap={8}>
                <Form.Item
                  name={['credential', 'api_key']}
                  className="rb:mb-0! rb:flex-1"
                  rules={[
                    { required: true, message: t('common.inputPlaceholder', { title: t('modelNew.api_key') }) },
                  ]}
                >
                  <Input.Password autoComplete="connection-password" placeholder={t('modelNew.newKeyPlaceholder')} />
                </Form.Item>
                {connection?.api_key_masked && (
                  <Button onClick={handleReplaceKey}>{t('common.cancel')}</Button>
                )}
              </Flex>
            </Form.Item>
          ) : (
            <Form.Item
              name={['credential', 'api_key']}
              label={t('modelNew.api_key')}
              rules={[
                { required: true, message: t('common.inputPlaceholder', { title: t('modelNew.api_key') }) },
              ]}
            >
              <Input.Password placeholder={t('model.apiKeyPlaceholder')} />
            </Form.Item>
          )}

          <Form.Item label={t('modelNew.modelsFieldLabel')} className="rb:mb-0!">
            <Flex align="center" gap={8}>
              <Input
                value={modelsText}
                onChange={event => setModelsText(event.target.value)}
                placeholder={t('modelNew.modelsInputPlaceholder')}
              />
              {canFetchModels && (
                <Button
                  icon={<SyncOutlined spin={fetching} />}
                  loading={fetching}
                  onClick={handleFetchModels}
                >
                  {t('modelNew.fetchModels')}
                </Button>
              )}
            </Flex>

            {fetchFailed && (
              <Flex align="center" gap={6} className={plazaCls.fetchModelsHint} role="status">
                <InfoCircleOutlined className={plazaCls.fetchModelsHintIcon} aria-hidden="true" />
                <span>{t('modelNew.fetchModelsHint')}</span>
              </Flex>
            )}

            {pickerVisible && (
              <ConnectionModelPicker
                key={discovered.map(item => item.model_id).join('|')}
                discovered={discovered}
                selectedIds={parsedModels}
                selectedSet={parsedSet}
                isEdit={isEdit}
                originalSet={originalSet}
                profiles={profiles}
                provider={connection?.provider ?? providerValue}
                onToggle={toggleModelId}
                onSelectAll={handleSelectAll}
                onClearAll={() => setModelsText('')}
                onEdit={handleOpenDraftEdit}
              />
            )}
          </Form.Item>
        </Form>
      </RbModal>

      <EditModelModal ref={draftEditRef} draftMode onSave={handleDraftSave} />
    </>
  );
});

ConnectionModal.displayName = 'ConnectionModal';

export default ConnectionModal;
