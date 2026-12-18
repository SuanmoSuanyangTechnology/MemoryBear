/**
 * Memory Extraction Engine Configuration Page
 * Configures entity deduplication, disambiguation, semantic anchoring, and pruning
 * Supports real-time testing with example data
 */

import { type FC, useState, useEffect, useMemo } from 'react'
import { useTranslation } from 'react-i18next'
import { useNavigate, useParams } from 'react-router-dom'
import { Row, Col, Space, Select, InputNumber, App, Form, Input, Flex, Tooltip, Divider, Button } from 'antd'
import clsx from 'clsx'

import Card from './components/Card'
import type { ConfigForm, Variable } from './types'
import { getMemoryExtractionConfig, updateMemoryExtractionConfig } from '@/api/memory'
import { getCustomWorkspaceModels } from '@/api/workspaces'
import type { Model } from '@/views/ModelManagement/types'
import ChatContent from '@/components/Chat/ChatContent'
import type { ChatItem } from '@/components/Chat/types'
import { configList, modelConfigList } from './constant'
import Result from './components/Result'
import { getDebugChatMock } from './components/result/debugChatMock'
import SwitchFormItem from '@/components/FormItem/SwitchFormItem'
import ModelSelect from '@/components/ModelSelect'
import RbSlider from '@/components/RbSlider';
import DescWrapper from '@/components/FormItem/DescWrapper'
import LabelWrapper from '@/components/FormItem/LabelWrapper'
import { useI18n } from '@/store/locale'
import { usePermission } from '@/hooks/usePermission'
import { formatDateTime } from '@/utils/format'

/** Available configuration section keys */
const keys = [
  'modelConfig',
  'storageLayerModule', 
  'arrangementLayerModule'
]

/**
 * Configuration description component
 */
const Desc: FC<{ config: Variable, className?: string; onlyMeaning?: boolean; }> = ({ config, className, onlyMeaning = false}) => {
  const { t } = useTranslation();
  return (
    <div className={className}>
      {!onlyMeaning && <Space size={8} className={clsx("rb:mt-1 rb:text-[12px] rb:text-[#5B6167] rb:font-regular rb:leading-4 ")}>
        {config.variableName && <span className="rb:font-regular">{t('memoryExtractionEngine.variableName')}: {config.variableName}</span>}
        {config.control && <span className="rb:font-regular">{t('memoryExtractionEngine.control')}: {t(`memoryExtractionEngine.${config.control}`)}</span>}
        {config.type && <span className="rb:font-regular">{t('memoryExtractionEngine.type')}: {config.type}</span>}
      </Space>}
    </div>
  )
}
const MemoryExtractionEngine: FC = () => {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const { id } = useParams()
  const navigate = useNavigate()
  const { language } = useI18n()
  const { hasAction } = usePermission()
  const [expandedKeys, setExpandedKeys] = useState<string[]>(keys)
  const [form] = Form.useForm<ConfigForm>()
  const values = Form.useWatch<ConfigForm>([], form)
  const [loading, setLoading] = useState(false)
  const [iterationPeriodDisabled, setIterationPeriodDisabled] = useState(false)
  const [isDefault, setIsDefault] = useState(true)
  const [customModels, setCustomModels] = useState<Record<string, Model[]>>({})

  /** Example conversation taken directly from the sample mock, split by language */
  const exampleMessages = useMemo<ChatItem[]>(() => getDebugChatMock(language),
  [language])

  useEffect(() => {
    let cancelled = false
    getCustomWorkspaceModels()
      .then(res => {
        if (!cancelled) {
          setCustomModels((res || {}) as Record<string, Model[]>)
        }
      })
      .catch(() => {
        if (!cancelled) setCustomModels({})
      })

    return () => {
      cancelled = true
    }
  }, [])

  useEffect(() => {
    document.title = [document.title.split(' - ')[0], t('memoryBear')].join(' - ')
  }, [language])

  useEffect(() => {
    if (values?.reflexion_range === 'database') {
      form.setFieldValue('iteration_period', 24)
      setIterationPeriodDisabled(true)
    } else {
      setIterationPeriodDisabled(false)
    }
  }, [values])

  /** Fetch configuration data */
  const getConfig = () => {
    if (!id) {
      return
    }
    getMemoryExtractionConfig(id).then(res => {
      const response = res as ConfigForm
      const initialValues: ConfigForm = {
        ...response,
        t_name_strict: Number(response.t_name_strict || 0),
        t_type_strict: Number(response.t_type_strict || 0),
        t_overall: Number(response.t_overall || 0),
      }
      setIsDefault(response.is_default || !hasAction('business.memory:update_config'))
      form.setFieldsValue(initialValues)
    })
  }
  useEffect(() => {
    if (id) {
      getConfig()
    }
  }, [id])

  /** Toggle section expansion */
  const handleExpand = (key: string) => {
    const newKeys = expandedKeys.includes(key) ? expandedKeys.filter(item => item !== key) : [...expandedKeys, key]

    setExpandedKeys(newKeys)
  }
  /** Save configuration */
  const handleSave = () => {
    if (!id) {
      return
    }
    setLoading(true)
    updateMemoryExtractionConfig({
      ...values,
      config_id: id,
    }).then(() => {
      message.success(t('common.saveSuccess'))
    })
    .finally(() => {
      setLoading(false)
    })
  }

  return (
    <>
      <Flex align="center" gap={4} className="rb:font-[MiSans-Bold] rb:text-[16px] rb:font-bold rb:leading-5.5 rb:mb-4!">
        {t('memoryExtractionEngine.title')}
        <Tooltip title={t('memoryExtractionEngine.subTitle')}>
          <div className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/common/question.svg')]"></div>
        </Tooltip>
      </Flex>

      <Row gutter={12} className="rb:h-[calc(100%-38px)]!">
        <Col span={12} className="rb:h-full!">
          <Form form={form} disabled={isDefault} className="rb:h-full!">
            <Flex vertical gap={12} className="rb:h-full! rb:overflow-y-auto">
              <div className="rb:bg-white rb:rounded-xl rb:py-2.5 rb:px-4">
                <Flex
                  align="center"
                  justify="space-between"
                  className="rb:font-[MiSans-Bold] rb:font-bold rb:cursor-pointer"
                  onClick={() => handleExpand('example')}
                >
                  {t('memoryExtractionEngine.example')}
                  <div className={clsx("rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/common/arrow_up.svg')]", {
                    'rb:rotate-180': !expandedKeys.includes('example'),
                    'rb:rotate-0': expandedKeys.includes('example'),
                  })}></div>
                </Flex>

                {expandedKeys.includes('example') &&
                  <div className="rb:mt-2.5 rb:mb-1.5">
                    <ChatContent
                      data={exampleMessages}
                      streamLoading={false}
                      contentClassNames="rb:max-w-full!"
                      labelFormat={(item) => formatDateTime(item.created_at)}
                      labelPosition="bottom"
                    />
                  </div>
                }
              </div>

              <Card
                title={
                  <Flex align="center" justify="space-between" className="rb:w-full!">
                    {t('memoryExtractionEngine.modelConfig')}
                    <Button type="link" disabled={false} className="rb:text-[12px]!" size="small" onClick={() => navigate('/space-config')}>
                      {t('menu.spaceConfig')}
                    </Button>
                  </Flex>
                }
                type="modelConfig"
                expanded={expandedKeys.includes('modelConfig')}
                handleExpand={handleExpand}
              >
                <Flex gap={12} vertical>
                  {modelConfigList.map(config => (
                    <div key={config.key} className="rb:bg-[#F6F6F6] rb:rounded-xl rb:p-3">
                      <LabelWrapper title={t(`memoryExtractionEngine.${config.key}`)} className="rb:mb-3!" />
                      <Form.Item
                        name={config.key}
                        className="rb:mb-0!"
                      >
                        <ModelSelect
                          isAutoFetch={false}
                          initialData={customModels[config.key.replace(/_id$/, '')]}
                          disabled={true}
                        />
                      </Form.Item>
                    </div>
                  ))}
                </Flex>
              </Card>

              <Flex vertical gap={16}>
                {configList.map((item, index) => (
                  <Card
                    type={item.type}
                    title={t(`memoryExtractionEngine.${item.type}`)}
                    key={index}
                    expanded={expandedKeys.includes(item.type)}
                    handleExpand={handleExpand}
                  >
                    <Flex gap={16} vertical>
                      {item.data.map(vo => (
                        <Flex
                          key={vo.title}
                          vertical
                          gap={10}
                          className="rb:bg-[#F6F6F6] rb:rounded-xl rb:p-3! rb:pt-2.5!"
                        >
                          <Space size={4} className="rb:text-[#212332] rb:font-medium rb:leading-5">
                            {t(`memoryExtractionEngine.${vo.title}`)}
                            <Tooltip title={t(`memoryExtractionEngine.${vo.title}SubTitle`)}>
                              <div className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/common/question.svg')]"></div>
                            </Tooltip>
                          </Space>

                          {vo.list.map(config => (
                            <div key={config.label} className="rb:bg-white rb:rounded-xl rb:p-3 rb:pr-2.5">
                              {config.control === 'button'
                                ? <SwitchFormItem
                                  title={t(`memoryExtractionEngine.${config.label}`)}
                                  name={config.variableName}
                                  desc={<DescWrapper desc={<Desc config={config} />} />}
                                  className="rb:mt-6"
                                />
                                : <>
                                  {config.meaning
                                    ? <Space size={4} className="rb:text-[#212332] rb:font-medium rb:leading-5">
                                      {t(`memoryExtractionEngine.${config.label}`)}
                                      <Tooltip
                                        classNames={{
                                          body: 'rb:min-w-[500px]!'
                                        }}
                                        title={<>
                                          {t('memoryExtractionEngine.Meaning')}: {t(`memoryExtractionEngine.${config.meaning}`)}

                                          {config.label === 'intelligentSemanticPruningThreshold' && <>
                                            <Flex justify="space-between" align="center" className="rb:text-[12px] rb:mb-1! rb:flex-nowrap!">
                                              <span className="rb:whitespace-nowrap">{t('memoryExtractionEngine.loose')} ←</span>
                                              <Divider className="rb:flex-1! rb:min-w-0!" />
                                              <span className="rb:whitespace-nowrap">→ {t('memoryExtractionEngine.strict')}</span>
                                            </Flex>

                                            <Row>
                                              <Col span={6} className="rb:text-center">
                                                0.0 <br/>
                                                | <br/>
                                                {t('memoryExtractionEngine.onlyDelete')}
                                              </Col>
                                              <Col span={6} className="rb:text-center">
                                                0.3 <br />
                                                | <br />
                                                {t('memoryExtractionEngine.semanticFiltering')}
                                              </Col>
                                              <Col span={6} className="rb:text-center">
                                                0.6 <br />
                                                | <br />
                                                {t('memoryExtractionEngine.sceneFocus')}
                                              </Col>
                                              <Col span={6} className="rb:text-center">
                                                0.9 <br />
                                              </Col>
                                            </Row>
                                          </>}
                                        </>}
                                      >
                                        <div className="rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/common/question.svg')]"></div>
                                      </Tooltip>
                                    </Space>
                                    : <div className="rb:text-[#212332] rb:font-medium rb:leading-5">
                                      {t(`memoryExtractionEngine.${config.label}`)}
                                    </div>
                                  }
                                  {config.control !== 'text' && <DescWrapper desc={<Desc config={config} />} />}
                                  <Form.Item
                                    name={config.variableName}
                                    className="rb:mb-0! rb:mt-2!"
                                  >
                                    {config.control === 'select'
                                      ? <Select
                                        disabled={isDefault || (config.variableName === 'iteration_period' && iterationPeriodDisabled)}
                                        options={config.options ? config.options.map(item => ({ ...item, label: t(`memoryExtractionEngine.${item.label}`) })) : []}
                                      />
                                      : config.control === 'slider'
                                      ? <>
                                        <RbSlider
                                          min={config.min || 0}
                                          max={config.max || 1}
                                          step={config.step || 0.01}
                                          isInput={true}
                                          prefix={<span className="rb:text-gray-600">{t('emotionEngine.currentValue')}:</span>}
                                          inputClassName="rb:w-[155px]!"
                                          classNames={isDefault ? { track: 'rb:bg-primary-600! rb:opacity-65' } : {}}
                                        />
                                      </>
                                      : config.control === 'inputNumber'
                                      ? <InputNumber min={config.min || 0} step={1} precision={0} className="rb:w-full!" placeholder={t('common.pleaseEnter')} />
                                      : config.control === 'text'
                                      ? <Input placeholder={t('common.pleaseEnter')} disabled />
                                      : null
                                    }
                                  </Form.Item>
                                </>
                              }
                            </div>
                          ))}
                        </Flex>
                      ))}
                    </Flex>
                  </Card>
                ))}
              </Flex>
            </Flex>
          </Form>
        </Col>
        <Col span={12} className="rb:h-full!">
          <Result
            loading={loading}
            handleSave={handleSave}
            disabled={isDefault}
            pruningEnabled={values?.pruning_enabled}
          />
        </Col>
      </Row>
    </>
  )
}
export default MemoryExtractionEngine