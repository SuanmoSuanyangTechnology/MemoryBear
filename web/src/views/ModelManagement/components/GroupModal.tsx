/**
 * Modal for creating / editing a model group (ordered member list + sequential routing).
 */

import { forwardRef, useEffect, useImperativeHandle, useMemo, useState } from 'react';
import clsx from 'clsx';
import { App, Button, Flex, Form, Input, Select } from 'antd';
import {
  ArrowDownOutlined,
  ArrowUpOutlined,
  CheckOutlined,
  DeleteOutlined,
} from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import RbModal from '@/components/RbModal';
import { COMPOSITE_MODEL_TYPES } from '../plazaConstants';
import { plazaCls } from '../plazaStyles';
import { formatTypeLabel, hasModelIcon } from '../plazaUtils';
import type {
  GroupModalRef,
  ModelGroup,
  ModelGroupMember,
  ModelGroupSaveInput,
} from '../plazaTypes';
import ModelEmblem from './ModelEmblem';
import { stringRegExp } from '@/utils/validator';

interface GroupFormValues {
  name?: string;
  type?: string;
  routing_strategy?: string;
}

interface GroupSelectOption {
  value: string;
  label: string;
  disabled?: boolean;
  member: ModelGroupMember;
}

interface GroupOptionGroup {
  label: string;
  options: GroupSelectOption[];
}

interface GroupModalProps {
  candidates: ModelGroupMember[];
  onSaveGroup: (input: ModelGroupSaveInput) => void | Promise<void>;
}

const GroupModal = forwardRef<GroupModalRef, GroupModalProps>(({
  candidates,
  onSaveGroup,
}, ref) => {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const [open, setOpen] = useState(false);
  const [group, setGroup] = useState<ModelGroup | null>(null);
  const [isEdit, setIsEdit] = useState(false);
  const [saving, setSaving] = useState(false);
  const [selected, setSelected] = useState<ModelGroupMember[]>([]);
  const [selectValue, setSelectValue] = useState<string | undefined>(undefined);
  const [form] = Form.useForm<GroupFormValues>();
  const groupType = Form.useWatch('type', form) || COMPOSITE_MODEL_TYPES[0];

  const officialMembers = useMemo<ModelGroupMember[]>(
    () => candidates.filter(member => member.source === 'official'),
    [candidates],
  );

  const customMembers = useMemo<ModelGroupMember[]>(
    () => candidates.filter(member => member.source === 'custom'),
    [candidates],
  );

  const memberMap = useMemo(() => {
    const map = new Map<string, ModelGroupMember>();
    candidates.forEach(member => map.set(member.id, member));
    return map;
  }, [candidates]);

  useEffect(() => {
    if (!open) return;
    form.resetFields();
    form.setFieldsValue({
      name: group?.name ?? '',
      type: group?.type || COMPOSITE_MODEL_TYPES[0],
      routing_strategy: group?.routing_strategy || 'sequential',
    });
    setSelected(group ? [...group.members] : []);
    setSelectValue(undefined);
  }, [open, group, form]);

  const memberKey = (member: ModelGroupMember) => (
    member.config_id
      ? `cfg:${member.config_id}`
      : `target:${member.provider.toLowerCase()}::${member.model_id.toLowerCase()}`
  );
  const selectedKeys = useMemo(() => new Set(selected.map(memberKey)), [selected]);

  const options = useMemo<GroupOptionGroup[]>(() => {
    const officialOptions = officialMembers.filter(member => member.type === groupType);
    const customOptions = customMembers.filter(member => member.type === groupType);
    const groups: GroupOptionGroup[] = [];
    if (officialOptions.length > 0) {
      groups.push({
        label: t('modelNew.groupSourceOfficial'),
        options: officialOptions.map(member => ({
          value: member.id,
          label: member.name,
          disabled: selectedKeys.has(memberKey(member)),
          member,
        })),
      });
    }
    if (customOptions.length > 0) {
      groups.push({
        label: t('modelNew.groupSourceCustom'),
        options: customOptions.map(member => ({
          value: member.id,
          label: member.connection_name ? `${member.name} (${member.connection_name})` : member.name,
          disabled: selectedKeys.has(memberKey(member)),
          member,
        })),
      });
    }
    return groups;
  }, [officialMembers, customMembers, groupType, selectedKeys, t]);

  const handleClose = () => {
    setGroup(null);
    setIsEdit(false);
    setSaving(false);
    setSelected([]);
    setSelectValue(undefined);
    form.resetFields();
    setOpen(false);
  };

  useImperativeHandle(ref, () => ({
    handleOpen: (nextGroup?: ModelGroup | null) => {
      setGroup(nextGroup ?? null);
      setIsEdit(Boolean(nextGroup));
      setSaving(false);
      setOpen(true);
    },
    handleClose,
  }));

  const handleTypeChange = (nextType: string) => {
    form.setFieldValue('type', nextType);
    setSelected(prev => prev.filter(member => member.type === nextType));
    setSelectValue(undefined);
  };

  const handleSelect = (value?: string) => {
    if (!value) return;
    const member = memberMap.get(String(value));
    if (member && !selectedKeys.has(memberKey(member))) {
      setSelected(prev => [...prev, member]);
      setSelectValue(undefined);
    }
  };

  const handleMove = (index: number, delta: number) => {
    setSelected((prev) => {
      const target = index + delta;
      if (target < 0 || target >= prev.length) return prev;
      const next = [...prev];
      const [moved] = next.splice(index, 1);
      next.splice(target, 0, moved);
      return next;
    });
  };

  const handleRemove = (id: string) => {
    setSelected(prev => prev.filter(member => member.id !== id));
  };

  const handleSave = () => {
    form.validateFields()
      .then((values) => {
        if (selected.length === 0) {
          message.warning(t('modelNew.groupSelectModelRequired'));
          return;
        }
        setSaving(true);
        const input: ModelGroupSaveInput = {
          id: group?.id,
          name: String(values.name || '').trim(),
          type: values.type || COMPOSITE_MODEL_TYPES[0],
          routing_strategy: 'sequential',
          members: selected,
        };
        return Promise.resolve(onSaveGroup(input))
          .then(() => {
            message.success(t(isEdit ? 'modelNew.groupUpdated' : 'modelNew.groupCreated'));
            handleClose();
          })
          .catch(() => setSaving(false));
      })
      .catch(() => {});
  };

  return (
    <RbModal
      title={t(isEdit ? 'modelNew.editModelGroup' : 'modelNew.createModelGroup')}
      open={open}
      onCancel={handleClose}
      width={560}
      footer={[
        <Button key="cancel" onClick={handleClose}>{t('common.cancel')}</Button>,
        <Button key="confirm" type="primary" loading={saving} onClick={handleSave}>{t('common.save')}</Button>,
      ]}
    >
      <Form form={form} layout="vertical">
        <Form.Item
          name="name"
          label={t('modelNew.groupName')}
          rules={[
            { required: true, message: t('common.inputPlaceholder', { title: t('modelNew.groupName') }) },
            { max: 50 },
            { pattern: stringRegExp, message: t('common.nameInvalid') },
          ]}
        >
          <Input placeholder={t('modelNew.groupNamePlaceholder')} />
        </Form.Item>

        <Form.Item name="type" label={t('modelNew.type')} rules={[{ required: true }]}>
          <Flex
            wrap
            gap={4}
            className={plazaCls.protocolSegmented}
            role="radiogroup"
            aria-label={t('modelNew.type')}
          >
            {COMPOSITE_MODEL_TYPES.map((modelType) => {
              const active = groupType === modelType;
              return (
                <button
                  key={modelType}
                  type="button"
                  role="radio"
                  aria-checked={active}
                  disabled={isEdit}
                  className={clsx(
                    plazaCls.protocolOption,
                    active ? plazaCls.protocolOptionActive : plazaCls.protocolOptionIdle,
                  )}
                  onClick={() => {
                    if (isEdit || active) return;
                    handleTypeChange(modelType);
                  }}
                >
                  {formatTypeLabel(modelType, t)}
                </button>
              );
            })}
          </Flex>
        </Form.Item>

        <Form.Item label={t('modelNew.groupModelsLabel')} required>
          <Select
            showSearch
            allowClear
            loading={false}
            value={selectValue}
            placeholder={t('modelNew.groupSelectModelPlaceholder', { type: formatTypeLabel(groupType, t) })}
            options={options}
            optionFilterProp="label"
            className="rb:w-full"
            onChange={value => handleSelect(value ? String(value) : undefined)}
            optionRender={(option) => {
              const data = option.data as unknown as GroupSelectOption;
              const member = data.member;
              if (!member) return option.label;
              return (
                <Flex align="center" gap={10} className={plazaCls.groupSelectOption}>
                  {hasModelIcon(member.logo, member.model_id || member.name, member.provider) && (
                    <ModelEmblem
                      type={member.type}
                      name={member.model_id || member.name}
                      logo={member.logo}
                      provider={member.provider}
                      size="sm"
                    />
                  )}
                  <Flex align="center" justify="space-between" gap={8} className={plazaCls.groupSelectInfo}>
                    <span className={plazaCls.groupSelectName}>{member.name}</span>
                    <span className={plazaCls.groupSelectMeta}>
                      {member.source === 'custom'
                        ? member.connection_name || t('modelNew.groupSourceCustom')
                        : t('modelNew.groupSourceOfficial')}
                    </span>
                  </Flex>
                </Flex>
              );
            }}
          />

          {selected.length > 0 && (
            <div className={plazaCls.groupSelectedList}>
              {selected.map((member, index) => (
                <Flex key={member.id} align="center" gap={10} className={plazaCls.groupSelectedRow}>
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
                    <div className={plazaCls.groupMemberSource}>
                      {member.source === 'custom'
                        ? `${t('modelNew.groupSourceCustom')} · ${member.connection_name || member.model_id}`
                        : t('modelNew.groupSourceOfficial')}
                    </div>
                  </div>
                  <Flex align="center" gap={2} className={plazaCls.groupRowControls}>
                    <button
                      type="button"
                      className={`${plazaCls.groupOrderBtn} ${plazaCls.groupOrderBtnHover}`}
                      aria-label={t('modelNew.moveUp')}
                      disabled={index === 0}
                      onClick={() => handleMove(index, -1)}
                    >
                      <ArrowUpOutlined />
                    </button>
                    <button
                      type="button"
                      className={`${plazaCls.groupOrderBtn} ${plazaCls.groupOrderBtnHover}`}
                      aria-label={t('modelNew.moveDown')}
                      disabled={index === selected.length - 1}
                      onClick={() => handleMove(index, 1)}
                    >
                      <ArrowDownOutlined />
                    </button>
                    <button
                      type="button"
                      className={`${plazaCls.groupOrderBtn} ${plazaCls.groupOrderBtnDangerHover}`}
                      aria-label={t('common.delete')}
                      onClick={() => handleRemove(member.id)}
                    >
                      <DeleteOutlined />
                    </button>
                  </Flex>
                </Flex>
              ))}
            </div>
          )}
        </Form.Item>

        <Form.Item name="routing_strategy" label={t('modelNew.routingStrategy')} className="rb:mb-0!">
          <Flex align="center" justify="space-between" gap={12} className={plazaCls.strategyCard} role="radio" aria-checked="true">
            <Flex vertical gap={2} className={plazaCls.strategyCardMain}>
              <span className={plazaCls.strategyCardTitle}>{t('modelNew.strategySequential')}</span>
              <span className={plazaCls.strategyCardDesc}>{t('modelNew.strategySequentialDesc')}</span>
            </Flex>
            <span className={plazaCls.strategyCheck} aria-hidden="true">
              <CheckOutlined />
            </span>
          </Flex>
        </Form.Item>
      </Form>
    </RbModal>
  );
});

GroupModal.displayName = 'GroupModal';

export default GroupModal;
