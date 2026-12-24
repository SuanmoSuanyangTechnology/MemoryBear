/**
 * Space Configuration Page
 * Configures default models for workspace (LLM, embedding, rerank)
 */

import { type FC, useEffect, useState } from 'react';
import { Form, App, Button, Skeleton, Flex, Tabs, type TabsProps, Descriptions, Row, Col } from 'antd';
import { InfoCircleFilled } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { MemoryLifecycle } from '@redbear/memory-brick';
import clsx from 'clsx';

import type { SpaceConfigData } from './types'
import {
  updateWorkspaceModels,
  getDefaultWorkspaceModel,
  getCustomWorkspaceModels,
} from '@/api/workspaces'
import RadioGroupCard from '@/components/RadioGroupCard'
import RbAlert from '@/components/RbAlert'
import Tag from '@/components/Tag'
import type { Modality, Model } from '@/views/ModelManagement/types'
import { getModelDisplayName } from '@/views/ModelManagement/utils'
import { isPrivateAvailable } from '@/utils/private'
import { getSpaceModelName, isSpaceModelDeprecated, SPACE_MODEL_FIELDS } from '@/utils/spaceModels'
import ModelSelect from '@/components/ModelSelect'
import { request } from '@/utils/request'
import { usePermission } from '@/hooks/usePermission'
import { useWorkspaceModels } from '@/store/workspaceModels'
import PageEmpty from '@/components/Empty/PageEmpty'
import EmbeddingAlert, { type Status } from './components/EmbeddingAlert';

import styles from './index.module.css'

/** Required base model selectors */
const baseModelFields: { name: string; label: string; required?: boolean }[] = [
  { name: 'llm', label: 'llmModel', required: true },
  { name: 'embedding', label: 'embeddingModel', required: true },
  { name: 'rerank', label: 'rerankModel', required: true },
]

/** Optional multimodal model selectors */
const multimodalModelFields: { name: string; label: string; modality: Modality }[] = [
  { name: 'vision', label: 'visionModel', modality: 'image' },
  { name: 'audio', label: 'audioModel', modality: 'audio' },
  { name: 'video', label: 'videoModel', modality: 'video' },
]

const SpaceConfig: FC = () => {
  const { t } = useTranslation();
  const { hasAction, hasTab, enforced } = usePermission();
  const { message, modal } = App.useApp();
  const fetchWorkspaceModels = useWorkspaceModels((state) => state.fetch);
  const workspaceConfig = useWorkspaceModels((state) => state.config);
  const [pageLoading, setPageLoading] = useState(false)
  const [form] = Form.useForm<SpaceConfigData>();
  const [loading, setLoading] = useState(false)
  const [reembedJobId, setReembedJobId] = useState<string | null | undefined>(null)
  const [reembedJobStatus, setReembedJobStatus] = useState<Status | undefined>(undefined)

  const values = Form.useWatch([], form);

  const [defaultModels, setDefaultModels] = useState<Record<string, Model>>({})
  const handleGetDefaultModels = () => {
    if (!isPrivateAvailable) {
      return
    }
    getDefaultWorkspaceModel().then(res => {
      setDefaultModels((res || {}) as Record<string, Model>)
    })
  }
  const [customModels, setCustomModels] = useState<Record<string, Model[]>>({})
  const [lastConfig, setLastConfig] = useState<SpaceConfigData>({} as SpaceConfigData)
  const handleGetCustomModels = () => {
    getCustomWorkspaceModels().then(res => {
      setCustomModels((res || {}) as Record<string, Model[]>)
    })
  }

  const currentConfig = workspaceConfig || lastConfig;
  const savedIsDefaultConfig = currentConfig?.is_default_config === true || currentConfig?.is_default_config === '1';
  type SpaceModelField = (typeof SPACE_MODEL_FIELDS)[number];
  const isSlotDeprecated = (field: SpaceModelField) => {
    if (savedIsDefaultConfig && typeof currentConfig?.[field.deprecatedKey] === 'boolean') {
      return isSpaceModelDeprecated(currentConfig, field.key);
    }
    return Boolean(defaultModels[field.key]?.is_deprecated);
  };
  const getSlotModelName = (field: SpaceModelField) => (
    (savedIsDefaultConfig ? getSpaceModelName(currentConfig, field.key) : null)
    || getModelDisplayName(defaultModels[field.key])
  );
  const deprecatedDefaultCount = SPACE_MODEL_FIELDS.filter(isSlotDeprecated).length;

  useEffect(() => {
    const allFields = [...baseModelFields, ...multimodalModelFields]
    
    allFields.forEach(field => {
      const currentValue = lastConfig[field.name as keyof SpaceConfigData]
      if (currentValue) {
        form.setFieldsValue({ [field.name]: currentValue })
      }
    })
  }, [customModels, lastConfig])

  useEffect(() => {
    if (!enforced || !hasTab('tenant.space_config:models')) return;

    setPageLoading(true)
    fetchWorkspaceModels().then((res) => {
      if (!res) return
      const { is_default_config, reembed_job_id } = res
      form.setFieldValue('is_default_config', is_default_config && isPrivateAvailable ? '1' : '0')
      setLastConfig(res)
      setReembedJobId(reembed_job_id)
    })
    .finally(() => {
      setPageLoading(false)
    })

    handleGetDefaultModels()
    handleGetCustomModels()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enforced, hasTab])

  const getFormData = ({ is_default_config, ...rest }: SpaceConfigData) => {
    const isDefaultConfig = is_default_config === '1' && isPrivateAvailable && Object.keys(defaultModels).length > 0
    if (isDefaultConfig) {
      [...baseModelFields, ...multimodalModelFields].map(field => {
        (rest as Record<string, any>)[field.name] = undefined
      })
    }
    return { ...rest, is_default_config: isDefaultConfig }
  }
  const saveConfig = (values: SpaceConfigData) => {
    setLoading(true)
    const rest = getFormData(values)
    return updateWorkspaceModels(rest)
      .then((res) => {
        const { workspace } = res as {workspace: SpaceConfigData};
        setLastConfig({ ...workspace })
        setReembedJobId(workspace.reembed_job_id)
        // Re-detect deprecated models globally so the space notice updates after saving
        fetchWorkspaceModels(true)
        message.success(t('common.updateSuccess'))
      })
      .catch(() => {})
      .finally(() => {
        setLoading(false)
      })
  }
  /** Save model configuration */
  const handleSave = () => {
    form
      .validateFields()
      .then((values: SpaceConfigData) => {
        const embeddingChanged = values.embedding !== lastConfig.embedding
        if (!embeddingChanged) {
          return saveConfig(values)
        }
        const modelName = values.is_default_config ? getModelDisplayName(defaultModels.embedding) : getModelDisplayName(customModels.embedding?.find(model => model.id === values.embedding)) || values.embedding
        modal.confirm({
          width: 540,
          centered: true,
          icon: null,
          classNames: {
            content: 'rb:p-6 rb:rounded-xl rb:overflow-hidden'
          },
          title: (
            <div>
              <div className="rb:text-[18px] rb:leading-6.5 rb:font-semibold">
                {t('space.embeddingSwitchConfirmTitle')}
              </div>
              <div className="rb:mt-1 rb:text-[13px] rb:leading-5 rb:font-normal rb:text-gray-600">
                {t('space.embeddingSwitchConfirmContent')}
              </div>
            </div>
          ),
          content: (
            <div className="rb:p-4 rb:rounded-xl rb:bg-gray-100 rb:text-gray-600 rb:text-[13px] rb:leading-5.5">
              <div>{t('space.embeddingSwitchTask', { model: modelName })}</div>
              <div className="rb:mt-5.5">{t('space.embeddingSwitchDuring')}</div>
              <ul className="rb:pl-3 rb:list-disc">
                <li>{t('space.embeddingSwitchSearchImpact')}</li>
                <li>{t('space.embeddingSwitchLocked')}</li>
                <li>{t('space.embeddingSwitchRecovery')}</li>
              </ul>
              <div className="rb:mt-5.5">{t('space.embeddingSwitchEstimate')}</div>
              <div className="rb:mt-5.5">{t('space.embeddingSwitchContinue')}</div>
            </div>
          ),
          footer: (_, { OkBtn, CancelBtn }) => (
            <Flex align="center" justify="flex-end" gap={12}>
              <CancelBtn />
              <OkBtn />
            </Flex>
          ),
          okText: t('space.embeddingSwitchConfirmAction'),
          cancelText: t('common.cancel'),
          okButtonProps: { style: { height: 36, margin: 0, paddingInline: 20, borderRadius: 8, background: '#191919', borderColor: '#191919', fontWeight: 600 } },
          cancelButtonProps: { style: { height: 36, margin: 0, paddingInline: 16, borderRadius: 8, borderColor: '#D0D5DD', color: '#344054' } },
          onOk: () => saveConfig(values),
        })
      })
  }
  const [activeTab, setActiveTab] = useState<'models' | 'memoryConfig'>('models')

  /** Tab key → tab permission code */
  const tabPermissionCode: Record<string, string> = {
    models: 'tenant.space_config:models',
    memoryConfig: 'tenant.space_config:memory',
  };
  const availableTabs = (['models', 'memoryConfig'] as const).filter((key) => !tabPermissionCode[key] || hasTab(tabPermissionCode[key]));
  const availableTabKeys = availableTabs.join(',');

  /** When the current tab lacks permission, switch to the first permitted tab */
  useEffect(() => {
    if (availableTabs.length > 0 && !availableTabs.includes(activeTab)) {
      setActiveTab(availableTabs[0]);
    }
  }, [availableTabKeys, activeTab]);

  /** Handle tab change */
  const handleChangeTab: TabsProps['onChange'] = (value) => {
    setActiveTab(value as ('models' | 'memoryConfig'))
  }
  const embeddingAlertChange = (id?: string | null, status?: Status) => {
    setReembedJobId(id)
    setReembedJobStatus(status)
  }

  // Show an empty page when both tabs lack permission
  if (availableTabs.length === 0) {
    return <PageEmpty />;
  }

  return (
    <div className="rb:bg-white rb:rounded-lg rb:p-6! rb:h-full rb:overflow-auto">
      <Flex vertical className="rb:max-w-205">
        <Flex vertical gap={6} className="rb:mb-2!">
          <div className="rb:font-[MiSans-Bold] rb:font-bold rb:text-[16px] rb:leading-5.5">{t('menu.spaceConfig')}</div>
          <div className="rb:text-gray-600 rb:text-[12px] rb:leading-4">{t('space.configAlert')}</div>
        </Flex>
        {isPrivateAvailable &&
          <Tabs
            items={availableTabs.map(key => ({
              label: t(`space.${key}`),
              key
            }))}
            activeKey={activeTab}
            onChange={handleChangeTab}
            className={clsx("rb:mb-1!", styles.tabs)}
          />
        }
        {activeTab === 'models' &&
          <>
            {pageLoading
              ? <Skeleton active />
              : (
                <Form
                  form={form}
                  layout="vertical"
                  disabled={!hasAction('tenant.space_config:models:save_config')}
                  initialValues={{ is_default_config: isPrivateAvailable ? '1' : '0' }}
                  className={`rb:flex-1! rb:overflow-hidden!${!hasAction('tenant.space_config:models:save_config') ? ' rb:pointer-events-none rb:opacity-60 rb:select-none' : ''}`}
                > 
                  <Flex vertical gap={4} className="rb:h-full! rb:overflow-hidden!">
                    <EmbeddingAlert reembedJobId={reembedJobId} onChange={embeddingAlertChange} className="rb:mb-4!" />
                    <div className="rb:flex-1! rb:overflow-x-hidden rb:overflow-y-auto">
                      {isPrivateAvailable && Object.keys(defaultModels).length > 0 &&
                        <Form.Item name="is_default_config" className="rb:mb-6!">
                          <RadioGroupCard
                            allowClear={false}
                            options={[
                              {
                                value: '1',
                                label: t('space.defaultConfigPackage'),
                                labelDesc: t('space.defaultConfigPackageDesc'),
                                recommend: true,
                              },
                              {
                                value: '0',
                                label: t('space.customConfig'),
                                labelDesc: t('space.customConfigDesc'),
                              },
                            ]}
                            className="rb:text-left! rb:px-5!"
                          />
                        </Form.Item>
                      }

                      {!isPrivateAvailable || Object.keys(defaultModels).length === 0 || values?.is_default_config === '0' ? (
                        <>
                          <Flex align="baseline" justify="space-between" gap={8} className="rb:pb-3! rb:mb-5! rb-border-b">
                            <div className="rb:font-semibold rb:leading-4.5 rb:border-l-4 rb:border-l-blue-500 rb:pl-2">{t('space.baseModel')}</div>
                            <span className="rb:text-[12px] rb:text-gray-600">{t('space.baseModelDesc')}</span>
                          </Flex>
                          <Row gutter={20}>
                            {baseModelFields.map(field => {
                              const isLocked = !!reembedJobId && field.name === 'embedding' && reembedJobStatus !== 'failed'
                              return (
                                <Col key={field.name} span={12}>
                                  <Form.Item
                                    label={t(`space.${field.label}`)}
                                    className="rb:font-medium rb:mb-5!"
                                    name={field.name}
                                    rules={[{ required: true, message: t('common.pleaseSelect') }]}
                                    extra={isLocked
                                      ? <span className="rb:text-orange-500">{t('space.reembedding.switchLockedNotice')}</span>
                                      : undefined
                                    }
                                  >
                                    <ModelSelect
                                      fieldNames={{ label: 'display_name', value: 'id' }}
                                      placeholder={t('common.pleaseSelect')}
                                      isAutoFetch={false}
                                      initialData={customModels[field.name]}
                                      disabled={isLocked}
                                    />
                                  </Form.Item>
                                </Col>
                              )
                            })}
                          </Row>

                          <Flex align="baseline" justify="space-between" gap={8} className="rb:pb-3! rb:mb-5! rb-border-b">
                            <div className="rb:font-semibold rb:leading-4.5 rb:border-l-4 rb:border-l-blue-500 rb:pl-2">{t('space.multimodalModel')}</div>
                            <span className="rb:text-[12px] rb:text-gray-600">{t('space.multimodalModelDesc')}</span>
                          </Flex>
                          <Row gutter={20}>
                            {multimodalModelFields.map(field => (
                              <Col key={field.name} span={12}>
                                <Form.Item
                                  label={t(`space.${field.label}`)}
                                  className="rb:font-medium rb:mb-5!"
                                  name={field.name}
                                >
                                  <ModelSelect
                                    fieldNames={{ label: 'display_name', value: 'id' }}
                                    placeholder={t('common.pleaseSelect')}
                                    isAutoFetch={false}
                                    initialData={customModels[field.name]}
                                  />
                                </Form.Item>
                              </Col>
                            ))}
                          </Row>
                        </>
                      ) : (
                        <Flex vertical gap={12}>
                          {deprecatedDefaultCount > 0 && (
                            <RbAlert color="blue" icon={<InfoCircleFilled />}>
                              {t('space.deprecatedModels.defaultConfigHint', { count: deprecatedDefaultCount })}
                            </RbAlert>
                          )}
                          <Descriptions
                            bordered
                            column={2}
                            items={SPACE_MODEL_FIELDS.map(field => ({
                              key: field.key,
                              label: t(field.labelKey),
                              children: (
                                <span className="rb:inline-flex rb:items-center rb:gap-1.5">
                                  <span>{getSlotModelName(field) || '-'}</span>
                                  {isSlotDeprecated(field) && (
                                    <Tag color="default">{t('modelNew.deprecated')}</Tag>
                                  )}
                                </span>
                              )
                            }))}
                            size="small"
                            className={styles.descriptions}
                          />
                        </Flex>
                      )}
                    </div>

                    <Flex gap={12} className="rb:shrink-0 rb:pt-10!">
                      {hasAction('tenant.space_config:models:save_config') && (
                        <Button type="primary" onClick={handleSave} loading={loading}>
                          {t('common.save')}
                        </Button>
                      )}
                    </Flex>
                  </Flex>
                </Form>
              )
            }
          </>
        }
        {isPrivateAvailable && activeTab === 'memoryConfig' && (
          <MemoryLifecycle
            request={request}
          />
        )}
      </Flex>
    </div>
  );
};

export default SpaceConfig;
