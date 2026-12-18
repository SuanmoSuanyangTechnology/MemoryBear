/*
 * Memory Retrieval Engine configuration page
 * Replicates the prototype: centrally configures recall scope, fusion ranking and result enhancement for tenant-side memory retrieval.
 * Only the 2 fields in the "Recall Scope" group (recall count limit, entity recall limit) are editable;
 * other fields show defaults but are read-only, and are not submitted on save.
 * Sections and fields are extracted to constant.ts, and index.tsx renders them data-driven.
 */

import React, { useState, useEffect, useCallback, useMemo } from 'react';
import { Form, Button, App, Space, Flex, InputNumber, Tooltip } from 'antd';
import { useNavigate, useParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import { getMemoryRetrievalConfig, updateMemoryRetrievalConfig } from '@/api/memory';
import type { ConfigForm, RetrievalFieldConfig, RetrievalSectionConfig } from './types';
import {
  RETRIEVAL_DEFAULTS,
  MODE_MATRIX,
  MODE_COLUMNS,
  MODE_GRID,
  retrievalConfigList,
} from './constant';
import SwitchFormItem from '@/components/FormItem/SwitchFormItem';
import RbSlider from '@/components/RbSlider';
import { useI18n } from '@/store/locale';
import { usePermission } from '@/hooks/usePermission';

/** Section container (gray background) */
const Section: React.FC<{ title: string; desc: string; children?: React.ReactNode }> = ({ title, desc, children }) => (
  <section className="rb:bg-gray-100 rb:rounded-xl rb:p-4">
    <div className="rb:mb-3">
      <div className="rb:text-[14px] rb:font-semibold rb:leading-5.5">{title}</div>
      <div className="rb:mt-0.5 rb:text-[12px] rb:leading-4.5 rb:text-gray-600">{desc}</div>
    </div>
    <Flex vertical gap={12}>
      {children}
    </Flex>
  </section>
)

/** Field container (white background) */
const Field: React.FC<{ title: string; desc?: string; children?: React.ReactNode }> = ({ title, desc, children }) => (
  <div className="rb:bg-white rb:rounded-xl rb:p-3">
    <div className="rb:text-[13px] rb:font-medium rb:leading-5 rb:text-gray-800">{title}</div>
    {desc && <div className="rb:mt-0.5 rb:text-[12px] rb:leading-4.5 rb:text-gray-600">{desc}</div>}
    {children}
  </div>
)

/**
 * Memory Retrieval Engine configuration component
 */
const RetrievalEngine: React.FC = () => {
  const { t } = useTranslation();
  const { hasAction } = usePermission();
  const { id } = useParams();
  const navigate = useNavigate();
  const [configData, setConfigData] = useState<ConfigForm>({} as ConfigForm);
  const [form] = Form.useForm<ConfigForm>();
  const { message: messageApi } = App.useApp();
  const [loading, setLoading] = useState(false);
  const { language } = useI18n();
  const [isDefault, setIsDefault] = useState(true);

  const values = Form.useWatch([], form);

  useEffect(() => {
    document.title = [document.title.split(' - ')[0], t('memoryBear')].join(' - ')
  }, [language, t])

  /** Read the Memory Retrieval Engine config (returns 2 recall scope fields + is_default) */
  const getConfigData = useCallback(() => {
    if (!id) return
    getMemoryRetrievalConfig(id)
      .then((res) => {
        const response = res as ConfigForm
        const initialValues = {
          ...RETRIEVAL_DEFAULTS,
          memory_recall_limit: Number(response.memory_recall_limit ?? RETRIEVAL_DEFAULTS.memory_recall_limit),
          entity_recall_limit: Number(response.entity_recall_limit ?? RETRIEVAL_DEFAULTS.entity_recall_limit),
        }
        setConfigData(initialValues as ConfigForm)
        setIsDefault(Boolean(response.is_default) || !hasAction('business.memory:update_config'))
        form.setFieldsValue(initialValues)
      })
      .catch(() => {
        console.error('Failed to load data')
      })
  }, [form, id, hasAction])

  useEffect(() => {
    getConfigData()
  }, [id, getConfigData])

  /** Max value of entity recall limit = min(memory_recall_limit, 10) */
  const entityLimitMax = useMemo(() => {
    const limit = values?.memory_recall_limit ?? RETRIEVAL_DEFAULTS.memory_recall_limit
    const recallLimit = Number(limit) || RETRIEVAL_DEFAULTS.memory_recall_limit
    return Math.min(recallLimit, 10)
  }, [values?.memory_recall_limit])

  /** After recall count limit is lowered, clamp entity recall limit to the limit when it is out of range */
  useEffect(() => {
    if (isDefault) return
    const entityLimit = form.getFieldValue('entity_recall_limit')
    if (typeof entityLimit === 'number' && entityLimit > entityLimitMax) {
      form.setFieldValue('entity_recall_limit', entityLimitMax)
    }
  }, [entityLimitMax, form, isDefault])

  /** Reset the form to the saved config */
  const handleReset = () => {
    form.setFieldsValue(configData)
  }

  /** Save config: only submit the 2 editable fields */
  const handleSave = () => {
    if (!id) return
    setLoading(true)
    updateMemoryRetrievalConfig({
      config_id: id,
      memory_recall_limit: values?.memory_recall_limit,
      entity_recall_limit: values?.entity_recall_limit,
    })
      .then(() => {
        messageApi.success(t('common.saveSuccess'))
        getConfigData()
      })
      .finally(() => {
        setLoading(false)
      })
  }

  /** Render a single field (switch or slider/number) */
  const renderField = (config: RetrievalFieldConfig) => {
    const disabled = config.editable ? isDefault : true
    const label = t(`retrievalEngine.${config.name}`)
    const desc = config.hasDesc ? t(`retrievalEngine.${config.name}_desc`) : undefined

    if (config.control === 'switch') {
      return (
        <SwitchFormItem
          key={config.name}
          title={label}
          name={config.name}
          desc={desc}
          disabled={disabled}
          className="rb:bg-white rb:rounded-xl rb:p-3!"
        />
      )
    }

    const isEntityLimit = config.name === 'entity_recall_limit'

    return (
      <Field key={config.name} title={label} desc={desc}>
        <Form.Item name={config.name} className="rb:mb-0! rb:mt-2!">
          {config.control === 'slider' ? (
            <RbSlider
              min={config.min ?? 0}
              max={config.max ?? 1}
              step={config.step ?? 1}
              isInput
              disabled={disabled}
              prefix={<span className="rb:text-gray-600">{config.sliderPrefix === 'semantic' ? t('retrievalEngine.semantic') : `${t('retrievalEngine.currentValue')}:`}</span>}
              inputClassName={config.sliderInputClassName}
              aria-label={label}
            />
          ) : (
            <InputNumber
              className="rb:w-full!"
              min={config.min ?? 0}
              max={isEntityLimit ? entityLimitMax : config.max}
              step={config.step ?? 1}
              precision={config.precision}
              disabled={disabled}
              aria-label={label}
            />
          )}
        </Form.Item>
      </Field>
    )
  }

  /** Render a single section */
  const renderSection = (section: RetrievalSectionConfig) => (
    <Section
      key={section.title}
      title={t(`retrievalEngine.${section.title}`)}
      desc={t(`retrievalEngine.${section.desc}`)}
    >
      {section.fields?.map(renderField)}
      {section.gridFields && (
        <div className="rb:grid rb:grid-cols-2 rb:gap-2">
          {section.gridFields.map(renderField)}
        </div>
      )}
    </Section>
  )

  return (
    <Flex vertical className="rb:h-full! rb:min-h-0! rb:bg-white rb:rounded-xl rb:p-3!">
      {/* Header */}
      <Flex align="center" justify="space-between" gap={16} className="rb:px-1! rb:mb-4!">
        <Flex vertical>
          <Flex align="center" gap={4}>
            <h1 className="rb:text-[16px] rb:font-[MiSans-Bold] rb:font-bold rb:leading-5.5 rb:text-gray-800">
              {t('retrievalEngine.retrievalEngineTitle')}
            </h1>
            <Tooltip title={t('retrievalEngine.retrievalEngineTitleDesc')}>
              <div className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/common/question.svg')]"></div>
            </Tooltip>
          </Flex>
          <div className="rb:mt-1 rb:text-[12px] rb:leading-4.5 rb:text-gray-600">
            {t('retrievalEngine.subtitle')}
          </div>
        </Flex>
        <Space>
          <Button type="link" onClick={() => navigate('/memory-conversation')}>
            {t('retrievalEngine.goToValidation')}
          </Button>
          <Button block disabled={isDefault} onClick={handleReset}>{t('common.reset')}</Button>
          <Button type="primary" loading={loading} disabled={isDefault} block onClick={handleSave}>{t('common.save')}</Button>
        </Space>
      </Flex>

      {/* Config content */}
      <Form
        form={form}
        layout="vertical"
        disabled={isDefault}
        initialValues={RETRIEVAL_DEFAULTS as Partial<ConfigForm>}
        className="rb:flex-1! rb:min-h-0! rb:overflow-y-auto! rb:pr-1!"
      >
        <Flex vertical gap={12}>
          {/* Retrieval mode (read-only capability matrix) */}
          <Section title={t('retrievalEngine.modeSection')} desc={t('retrievalEngine.modeSectionDesc')}>
            <div className="rb:overflow-x-auto">
              <div className={`${MODE_GRID} rb:px-3 rb:pb-1.5 rb:text-[11px] rb:leading-4 rb:text-gray-600`}>
                <span>{t('retrievalEngine.mode')}</span>
                {MODE_COLUMNS.map((col) => (
                  <span key={col} className="rb:text-center">{t(`retrievalEngine.${col}`)}</span>
                ))}
                <span>{t('retrievalEngine.scene')}</span>
              </div>
              {MODE_MATRIX.map((mode) => (
                <div key={mode.key} className={`${MODE_GRID} rb:bg-white rb-border rb:rounded-xl rb:px-3 rb:py-2.5 rb:mt-1.5`}>
                  <span className="rb:text-[13px] rb:font-semibold rb:leading-5">{t(`retrievalEngine.mode_${mode.key}`)}</span>
                  <span className="rb:text-center rb:text-[12px] rb:leading-4.5">{mode.split}</span>
                  <span className="rb:text-center rb:text-[12px] rb:leading-4.5">{t(`retrievalEngine.${mode.search}`)}</span>
                  <span className={`rb:text-center rb:text-[12px] rb:leading-4.5 ${mode.relation === '—' ? 'rb:text-[#B3B9C2]' : 'rb:text-gray-900'}`}>{mode.relation}</span>
                  <span className={`rb:text-center rb:text-[12px] rb:leading-4.5 ${mode.summary === '—' ? 'rb:text-[#B3B9C2]' : 'rb:text-gray-900'}`}>{mode.summary}</span>
                  <span className={`rb:text-center rb:text-[12px] rb:leading-4.5 ${mode.rerank === '—' ? 'rb:text-[#B3B9C2]' : 'rb:text-gray-900'}`}>{mode.rerank}</span>
                  <span className="rb:text-[12px] rb:leading-4.5 rb:text-gray-600">{t(`retrievalEngine.mode_${mode.key}_scene`)}</span>
                </div>
              ))}
            </div>
          </Section>

          {/* Other sections (data-driven) */}
          {retrievalConfigList.map(renderSection)}
        </Flex>
      </Form>
    </Flex>
  )
}

export default RetrievalEngine
