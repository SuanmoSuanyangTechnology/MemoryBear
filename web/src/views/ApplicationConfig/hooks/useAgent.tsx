import { useEffect, useRef, useState, useImperativeHandle, useMemo, useCallback } from 'react';
import { useTranslation } from 'react-i18next'
import { useParams } from 'react-router-dom';
import { Form, App, Flex } from 'antd'

import type {
  ModelConfigModalRef,
  ChatData,
  Config,
  ModelConfig,
  AgentRef,
  AiPromptModalRef,
  Source,
  ChatVariableConfigModalRef,
  FeaturesConfigForm
} from '../types'
import type { Variable } from '../components/VariableList/types'
import type { Model } from '@/views/ModelManagement/types'
import { getModelList, getModelInfo } from '@/api/models';
import { saveAgentConfig, getApplicationConfig } from '@/api/application'
import { getMemoryConfigList } from '@/api/memory'
import type { Memory } from '@/views/MemoryManagement/types'
import { useUser } from '@/store/user';
import { getListLogoUrl, getModelDisplayName } from '@/views/ModelManagement/utils';
import Tag from '@/components/Tag'
import { appendMissingOpeningStatementVariables, buildAgentSaveParams, extractPromptVariables, buildVariablesFromNames, findInvalidVariables } from './agentHelpers'
import { useConfigVersion } from './useConfigVersion'
import { useOpeningStatementSync } from './useOpeningStatementSync'
import { normalizeSavedAgent } from './modelContract'

/**
 * Encapsulates all state, effects and handlers of the Agent configuration
 * screen. Keeping the logic here lets Agent.tsx stay a thin view layer.
 *
 * @param ref - Forwarded ref exposing the imperative AgentRef API
 * @param onFeaturesLoad - Callback fired when features config is (re)loaded
 */
export function useAgent(
  ref: React.ForwardedRef<AgentRef>,
  onFeaturesLoad?: (features: FeaturesConfigForm | undefined) => void
) {
  const { t } = useTranslation()
  const { id } = useParams();
  const { message, modal } = App.useApp()
  const { storageType } = useUser()
  const [form] = Form.useForm()
  const [data, setData] = useState<Config | null>(null);
  const modelConfigModalRef = useRef<ModelConfigModalRef>(null)
  const [modelList, setModelList] = useState<Model[]>([])
  const [modelsLoaded, setModelsLoaded] = useState(false)
  const [defaultModel, setDefaultModel] = useState<Model | null>(null)
  const [chatList, setChatList] = useState<ChatData[]>([])
  const values = Form.useWatch<Config>([], form)
  const version = useConfigVersion()
  const lastSaved = useRef<Config | undefined>(undefined)
  const latestValues = useRef(values)
  useEffect(() => {
    latestValues.current = values
  }, [values])

  useEffect(() => {
    getModels()
    getData()
  }, [id])

  const [activeMemoryConfig, setActiveMemoryConfig] = useState<Memory | null>(null)
  const getActiveMemoryConfig = () => {
    getMemoryConfigList()
      .then((res) => {
        setActiveMemoryConfig((res as Memory[]).find(item => item.is_active) || null)
      })
      .catch(() => {
        setActiveMemoryConfig(null)
      })
  }
  useEffect(() => {
    if (storageType === 'neo4j') {
      getActiveMemoryConfig()
    } else {
      setActiveMemoryConfig(null)
    }
  }, [storageType])


  /**
   * Fetch agent configuration data
   */
  const getData = () => {
    getApplicationConfig(id as string).then(res => {
      const response = normalizeSavedAgent(res as Config)
      version.check(response)
      const { skills, variables } = response
      const allSkills = Array.isArray(skills?.skill_ids) ? skills?.skill_ids.map(vo => ({ id: vo })) : []
      const allTools = Array.isArray(response.tools) ? response.tools : []
      const variableList = variables?.map((item, index) => ({
        ...item,
        index
      })) || []
      form.setFieldsValue({
        ...response,
        tools: allTools,
        memory: {
          ...response.memory,
        },
        skills: {
          ...skills,
          skill_ids: allSkills
        },
        variables: [...variableList]
      })
      updateVariableList([...variableList])
      setData({
        ...response,
        tools: allTools
      })
      onFeaturesLoad?.(response.features)
    }).catch(() => {})
  }

  /**
   * Refresh configuration after model changes
   * @param vo - Model configuration
   * @param type - Source type (model or chat)
   */
  const refresh = (vo: ModelConfig, type: Source) => {
    if (type === 'model') {
      const { default_model_config_id, input_modalities, output_modalities, ...rest } = vo
      if (default_model_config_id !== values.default_model_config_id) {
        const fileUpload = { ...values.features?.file_upload }
        Object.keys(fileUpload).forEach(key => {
          if (key.includes('enabled')) {
            (fileUpload as Record<string, any>)[key] = false
          }
        })
        form.setFieldValue(['features', 'file_upload'], fileUpload)
        message.warning(t('application.resetFeaturesTip'))
      }
      form.setFieldsValue({
        default_model_config_id,
        input_modalities,
        output_modalities,
        model_parameters: {...rest}
      })
      if (default_model_config_id === values?.default_model_config_id) {
        const label = defaultModel?.id === default_model_config_id && getModelDisplayName(defaultModel) ? getModelDisplayName(defaultModel) : vo.label || ''
        setChatList([{
          label: label as string,
          model_config_id: default_model_config_id,
          model_parameters: {...rest},
          list: []
        }])
      }
    } else if (type === 'chat') {
      if (chatList.length >= 4) {
        message.warning(t('application.maxChatCount'))
        return
      }
      const { label, default_model_config_id, ...reset } = vo

      setChatList((prev: ChatData[]) => {
        const newChatItem: ChatData = {
          label,
          model_config_id: default_model_config_id,
          model_parameters: {...reset},
          list: []
        };
        if (prev.some(item => item.model_config_id === default_model_config_id)) return prev
        return [
          ...(prev || []).map(item => ({
            ...item,
            conversation_id: undefined,
            list: []
          })),
          newChatItem
        ];
      })
    }
  }

  /**
   * Open model configuration modal
   */
  const handleModelConfig = () => {
    modelConfigModalRef.current?.handleOpen('model', { ...defaultModel, model_parameters : values?.model_parameters })
  }
  /**
   * Clear all debugging chat sessions
   */
  const handleClearDebugging = () => {
    setChatList([])
  }

  /**
   * Save agent configuration
   * @param flag - Whether to show success message
   * @returns Promise that resolves when save is complete
   */
  const handleSave = async (flag = true) => {
    if (!data || !values) throw new Error('Agent configuration unavailable')
    const changed = () => latestValues.current !== values
    if (lastSaved.current === values) return version.verify(changed)
    const params = buildAgentSaveParams(data, values)
    await version.save(
      config_version => saveAgentConfig(data.app_id, { ...params, config_version }),
      changed,
    )
    lastSaved.current = values
    if (flag) message.success({ content: t('common.saveSuccess'), duration: 1 })
  }
  /**
   * Fetch available models list
   */
  const getModels = () => {
    getModelList({ type: 'llm' })
      .then(res => {
        setModelList(res as Model[])
      })
      .finally(() => {
        setModelsLoaded(true)
      })
  }
  /**
   * Add new model for debugging
   */
  const handleAddModel = () => {
    modelConfigModalRef.current?.handleOpen('chat')
  }
  useEffect(() => {
    const modelConfigId = values?.default_model_config_id
    if (!modelConfigId || !modelsLoaded) return

    const applyModel = (model: Model | null | undefined) => {
      setDefaultModel(model as Model | null)

      if (model?.is_available) {
        setChatList([{
          label: getModelDisplayName(model as Model | undefined) || '',
          model_config_id: model?.id,
          model_parameters: {...(values?.model_parameters || {})} as unknown as ModelConfig,
          list: []
        }])
      }
      if (model) {
        form.setFieldsValue({ input_modalities: model.input_modalities, output_modalities: model.output_modalities })
        form.setFieldValue(['model_parameters', 'features'], model.features || [])
      }
    }

    const filterValue = modelList.find(item => item.id === modelConfigId)
    if (filterValue) {
      applyModel(filterValue)
      return
    }

    let cancelled = false
    getModelInfo(modelConfigId)
      .then((res) => {
        if (!cancelled) applyModel(res as Model)
      })
      .catch(() => {
        if (!cancelled) applyModel(null)
      })

    return () => {
      cancelled = true
    }
  }, [modelList, modelsLoaded, values?.default_model_config_id])

  useImperativeHandle(ref, () => ({
    handleSave,
    features: values?.features
  }))

  const aiPromptModalRef = useRef<AiPromptModalRef>(null)
  /**
   * Open AI prompt generation modal
   */
  const handlePrompt = () => {
    aiPromptModalRef.current?.handleOpen()
  }
  /**
   * Update prompt and extract variables
   * @param value - New prompt value
   */
  const updatePrompt = (value?: string) => {
    if (!value) return
    form.setFieldValue('system_prompt', value)
    updateVariableList(extractPromptVariables(value))
  }

  /**
   * Update variable list
   * @param list - New variable list
   */
  const updateVariableList = (list: Variable[]) => {
    form.setFieldValue('variables', [...list])
    setChatVariables([...list])
  }
  const chatVariableConfigModalRef = useRef<ChatVariableConfigModalRef>(null)
  const [chatVariables, setChatVariables] = useState<Variable[]>([])
  /**
   * Open chat variable configuration modal
   */
  const handleOpenVariableConfig = () => {
    chatVariableConfigModalRef.current?.handleOpen(chatVariables)
  }

  /**
   * Save chat variable configuration
   * @param values - Variable values
   */
  const handleSaveChatVariable = (variables: Variable[]) => {
    setChatVariables(variables)
  }
  useEffect(() => {
    setChatVariables(values?.variables || [])
  }, [values?.variables])

  const handleSaveFeaturesConfig = (value: FeaturesConfigForm) => {
    form.setFieldValue('features', value)
    onFeaturesLoad?.(value)

    const variables = values?.variables || []
    const nextVariables = appendMissingOpeningStatementVariables(
      value.opening_statement,
      variables,
    )
    if (nextVariables !== variables) {
      updateVariableList(nextVariables)
    }
  }
  const modelLogo = useMemo(() => {
    return defaultModel?.name && getListLogoUrl(defaultModel.provider, defaultModel.logo as string)
  }, [defaultModel])

  useOpeningStatementSync({
    openingStatement: values?.features?.opening_statement,
    defaultModel,
    chatVariables,
    chatListLength: chatList.length,
    setChatList,
  })

  const updateVariables = useCallback((value?: string) => {
    if (!value) return
    const invalid = findInvalidVariables(value, chatVariables.map((v: Variable) => v.name))

    if (invalid.length > 0) {
      modal.confirm({
        title: t('application.promptInvalidVariablesTitle'),
        content: <Flex gap={8} wrap>{invalid.map((vo, index) => <Tag key={index} className="rb:break-all">{'{{'}{vo}{'}}'}</Tag>)}</Flex>,
        okText: t('common.confirm'),
        cancelText: t('common.cancel'),
        onOk: () => {
          updateVariableList([...chatVariables, ...buildVariablesFromNames(invalid)])
        },
      })
    }
  }, [chatVariables, modal, updateVariableList, t])

  return {
    form,
    values,
    defaultModel,
    modelLogo,
    chatVariables,
    activeMemoryConfig,
    chatList,
    setChatList,
    modelConfigModalRef,
    aiPromptModalRef,
    chatVariableConfigModalRef,
    handleModelConfig,
    handleClearDebugging,
    handleSave,
    handleAddModel,
    handlePrompt,
    handleOpenVariableConfig,
    handleSaveChatVariable,
    handleSaveFeaturesConfig,
    updatePrompt,
    updateVariables,
    refresh,
  }
}
