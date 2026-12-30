/**
 * Modal for editing a custom model's profile (display name, type, modalities, features).
 */

import { forwardRef, useEffect, useImperativeHandle, useState } from 'react';
import { Button, Checkbox, Flex, Form, Input, Select } from 'antd';
import { InfoCircleOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import RbModal from '@/components/RbModal';
import {
  FEATURE_OPTIONS,
  INPUT_MODALITY_OPTIONS,
  MODEL_CONFIG_TYPES,
  OUTPUT_MODALITY_OPTIONS,
} from '../plazaConstants';
import { plazaCls } from '../plazaStyles';
import { buildCapability, formatTypeLabel, getForcedOutputModalities } from '../plazaUtils';
import type {
  CustomModel,
  EditModelModalRef,
  ModelProfilePayload,
} from '../plazaTypes';
import { stringRegExp } from '@/utils/validator';

interface EditModelFormValues {
  name?: string;
  type?: string;
  input_modalities?: string[];
  output_modalities?: string[];
  features?: string[];
}

interface EditModelModalProps {
  draftMode?: boolean;
  onSave: (model: CustomModel, payload: ModelProfilePayload) => void | Promise<void>;
}

const EditModelModal = forwardRef<EditModelModalRef, EditModelModalProps>(({
  draftMode = false,
  onSave,
}, ref) => {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [model, setModel] = useState<CustomModel | null>(null);
  const [loading, setLoading] = useState(false);
  const [form] = Form.useForm<EditModelFormValues>();
  const watchedType = Form.useWatch('type', form);
  const forcedOutput = getForcedOutputModalities(watchedType);
  const catalogLocked = Boolean(model?.catalog_model_id);

  useEffect(() => {
    if (!open) return;
    form.resetFields();
    if (!model) return;
    const nextType = model.type || undefined;
    const nextForcedOutput = getForcedOutputModalities(nextType);
    const rawFeatures = model.features?.length ? model.features : (model.capability ?? []);
    const nextFeatures = rawFeatures.filter(feature => (
      (FEATURE_OPTIONS as readonly string[]).includes(feature)
    ));
    form.setFieldsValue({
      name: model.name,
      type: nextType,
      input_modalities: model.input_modalities ?? [],
      output_modalities: nextForcedOutput ?? model.output_modalities ?? [],
      features: nextFeatures,
    });
  }, [open, model, form]);

  const handleClose = () => {
    setModel(null);
    setLoading(false);
    form.resetFields();
    setOpen(false);
  };

  useImperativeHandle(ref, () => ({
    handleOpen: (nextModel?: CustomModel | null) => {
      setModel(nextModel ?? null);
      setOpen(true);
    },
    handleClose,
  }));

  const handleSave = () => {
    form.validateFields()
      .then((values) => {
        if (!model) return;
        setLoading(true);
        const inputs = values.input_modalities ?? [];
        const outputs = (values.type ? getForcedOutputModalities(values.type) : undefined)
          ?? values.output_modalities
          ?? [];
        const features = values.features ?? [];
        const payload: ModelProfilePayload = {
          name: String(values.name || '').trim(),
          model_id: model.model_id,
          type: values.type ?? '',
          input_modalities: inputs,
          output_modalities: outputs,
          capability: buildCapability(inputs, features),
          description: model.description ?? '',
          logo: model.logo ?? '',
        };
        return Promise.resolve(onSave(model, payload))
          .then(() => handleClose())
          .catch(() => setLoading(false));
      })
      .catch(() => {});
  };

  const renderChecks = (options: readonly string[], labelPrefix: string) => (
    <Flex wrap gap={12} className={plazaCls.modelFormChecks}>
      {options.map(value => (
        <Checkbox key={value} value={value} disabled={catalogLocked}>
          {t(`${labelPrefix}${value}`)}
        </Checkbox>
      ))}
    </Flex>
  );

  return (
    <RbModal
      title={t('modelNew.editModel')}
      open={open}
      onCancel={handleClose}
      width={520}
      footer={[
        <Button key="cancel" onClick={handleClose}>{t('common.cancel')}</Button>,
        <Button key="confirm" type="primary" loading={loading} onClick={handleSave}>{t('common.save')}</Button>,
      ]}
    >
      {draftMode && (
        <Flex align="center" gap={6} className={plazaCls.modelEditDraftHint} role="note">
          <InfoCircleOutlined className={plazaCls.fetchModelsHintIcon} aria-hidden="true" />
          <span>{t('modelNew.pendingModelEditTip')}</span>
        </Flex>
      )}
      <Form form={form} layout="vertical">
        <Form.Item
          name="name"
          label={t('modelNew.displayName')}
          rules={[
            { required: true, message: t('common.inputPlaceholder', { title: t('modelNew.displayName') }) },
            { max: 50 },
            { pattern: stringRegExp, message: t('common.nameInvalid') },
          ]}
        >
          <Input placeholder={t('modelNew.displayNameOptional')} />
        </Form.Item>

        <Form.Item label={t('modelNew.modelId')}>
          <Input value={model?.model_id || ''} disabled />
        </Form.Item>

        <Form.Item name="type" label={t('modelNew.type')}>
          <Select
            allowClear
            disabled={catalogLocked}
            placeholder={t('modelNew.typePlaceholder')}
            options={MODEL_CONFIG_TYPES.map(value => ({ value, label: formatTypeLabel(value, t) }))}
            onChange={(value?: string) => {
              const previousForced = getForcedOutputModalities(watchedType);
              const nextForced = getForcedOutputModalities(value);
              form.setFieldValue('type', value);
              if (nextForced) {
                form.setFieldValue('output_modalities', nextForced);
              } else if (previousForced) {
                form.setFieldValue('output_modalities', []);
              }
            }}
          />
        </Form.Item>

        <Form.Item name="input_modalities" label={t('modelNew.inputModalities')}>
          <Checkbox.Group disabled={catalogLocked}>
            {renderChecks(INPUT_MODALITY_OPTIONS, 'modelNew.')}
          </Checkbox.Group>
        </Form.Item>

        <Form.Item label={t('modelNew.outputModalities')}>
          {forcedOutput ? (
            <span className={plazaCls.typePill}>{t(`modelNew.${forcedOutput[0]}`)}</span>
          ) : (
            <Form.Item name="output_modalities" noStyle>
              <Checkbox.Group disabled={catalogLocked}>
                {renderChecks(OUTPUT_MODALITY_OPTIONS, 'modelNew.')}
              </Checkbox.Group>
            </Form.Item>
          )}
        </Form.Item>

        <Form.Item name="features" label={t('modelNew.capabilityFeatures')}>
          <Checkbox.Group disabled={catalogLocked}>
            {renderChecks(FEATURE_OPTIONS, 'modelNew.capabilityShort_')}
          </Checkbox.Group>
        </Form.Item>
      </Form>
    </RbModal>
  );
});

EditModelModal.displayName = 'EditModelModal';

export default EditModelModal;
