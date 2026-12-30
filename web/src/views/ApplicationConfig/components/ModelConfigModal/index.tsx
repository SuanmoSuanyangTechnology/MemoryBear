/**
 * Model Configuration Modal
 * Allows configuring model parameters like temperature, max_tokens, top_p, etc.
 * Supports different sources: model, chat, and multi_agent
 */

import { forwardRef, useImperativeHandle, useState, useEffect } from 'react';
import { Form, type SelectProps, Checkbox, Button } from 'antd';
import { useTranslation } from 'react-i18next';
import { useParams } from 'react-router-dom';

import type { ModelConfig, ModelConfigModalRef, Config, Source } from '../../types'
import type { Model } from '@/views/ModelManagement/types'
import RbModal from '@/components/RbModal'
import RbSlider from '@/components/RbSlider'
import ModelSelect from '@/components/ModelSelect'
import { resetAppModelConfig } from '@/api/application';
import { configFields, minThinkingBudgetTokens, defaultThinkingBudgetTokens } from './constants'
import { getModelDisplayName } from '@/views/ModelManagement/utils'

const FormItem = Form.Item;

/**
 * Component props
 */
interface ModelConfigModalProps {
  /** Callback to update model configuration */
  refresh: (values: ModelConfig, type: Source) => void;
  /** Application configuration data */
  data: Config;
}

const omitOutputSettings = (modelParameters?: ModelConfig | null): ModelConfig => {
  const filteredParameters = { ...(modelParameters ?? {}) };
  delete filteredParameters.deep_thinking;
  delete filteredParameters.json_output;
  return filteredParameters;
};

const ModelConfigModal = forwardRef<ModelConfigModalRef, ModelConfigModalProps>(({
  refresh,
  data,
}, ref) => {
  const { t } = useTranslation();
  const { id } = useParams();
  const [visible, setVisible] = useState(false);
  const [form] = Form.useForm<ModelConfig>();
  const [source, setSource] = useState<Source>('model')

  const values = Form.useWatch([], form);

  /** Close modal and reset form */
  const handleClose = () => {
    setVisible(false);
    form.resetFields();
  };

  /** Open modal with configuration source */
  const handleOpen = (source: Source, model?: any) => {
    setSource(source)
    if (source === 'model') {
      form.setFieldsValue({
        ...(data?.model_parameters || {}),
        default_model_config_id: data.default_model_config_id,
        input_modalities: model?.input_modalities ?? data.input_modalities ?? data.model_parameters?.input_modalities,
        output_modalities: model?.output_modalities ?? data.output_modalities ?? data.model_parameters?.output_modalities,
        features: model?.features ?? data.model_parameters?.features ?? []
      })
    } else if (source === 'multi_agent') {
      if (model) {
        form.setFieldsValue({
          ...(model || {}),
          default_model_config_id: model.default_model_config_id,
          input_modalities: model?.input_modalities ?? data.input_modalities ?? data.model_parameters?.input_modalities,
          output_modalities: model?.output_modalities ?? data.output_modalities ?? data.model_parameters?.output_modalities,
          features: model?.features ?? data.model_parameters?.features ?? []
        })
      } else {
        form.setFieldsValue({
          ...(data?.model_parameters || {}),
          default_model_config_id: undefined,
          input_modalities: [],
          output_modalities: [],
          features: []
        })
      }
    } else if (source === 'chat') {
      if (model) {
        form.setFieldsValue({
          ...(model?.model_parameters || {}),
          default_model_config_id: model.default_model_config_id
        })
      } else {
        form.setFieldsValue({
          ...(data?.model_parameters || {}),
          default_model_config_id: undefined
        })
      }
    }
    setVisible(true);
  };
  /** Save model configuration */
  const handleSave = () => {
    form
      .validateFields()
      .then(() => {
        refresh(values, source)
        handleClose()
      })
      .catch((err) => {
        console.log('err', err)
      });
  }
  /** Handle model selection change */
  const handleChange: SelectProps['onChange'] = (_value, option) => {
    const modelOption = option as Model | undefined
    const newValues: ModelConfig = {
      input_modalities: modelOption?.input_modalities,
      output_modalities: modelOption?.output_modalities,
      features: modelOption?.features ?? [],
      deep_thinking: modelOption?.features?.includes('thinking_only') || modelOption?.features?.includes('thinking'),
      thinking_budget_tokens: defaultThinkingBudgetTokens,
      json_output: false,
    }
    if (source === 'chat') {
      newValues.label = getModelDisplayName(modelOption)
    }
    form.setFieldsValue(newValues)
  }

  /** Expose methods to parent component */
  useImperativeHandle(ref, () => ({
    handleOpen,
    handleClose
  }));

  useEffect(() => {
    form.setFieldsValue(omitOutputSettings(data?.model_parameters))
  }, [data?.model_parameters, form])

  useEffect(() => {
    if (values?.deep_thinking && !values?.thinking_budget_tokens) {
      form.setFieldValue('thinking_budget_tokens', defaultThinkingBudgetTokens)
    }
  }, [form, values?.deep_thinking, values?.thinking_budget_tokens])

  const handleReset = () => {
    if (!id) return
    resetAppModelConfig(id).then((res) => {
      form.setFieldsValue(omitOutputSettings((res || {}) as Config['model_parameters']))
    })
  }

  return (
    <RbModal
      title={t('application.modelConfig')}
      open={visible}
      onCancel={handleClose}
      footer={[
        <Button key="reset" onClick={handleReset}>{t('application.resetDefault')}</Button>,
        <Button key="apply" type="primary" onClick={handleSave}>{t('application.apply')}</Button>,
      ]}
    >
      <Form
        form={form}
        layout="vertical"
        className="rb:ml-1.75!"
      >
        <FormItem
          name="default_model_config_id"
          label={t('application.currentModel')}
          rules={[{ required: true, message: t('common.pleaseSelect') }]}
        >
          <ModelSelect
            params={{type: 'llm'}}
            placeholder={t('common.pleaseSelect')}
            onChange={handleChange}
          />
        </FormItem>
        <FormItem name="features" hidden />
        <FormItem name="input_modalities" hidden />
        <FormItem name="output_modalities" hidden />
        <FormItem name="json_output" valuePropName="checked" hidden={!(values?.features?.includes('json_output'))}>
          <Checkbox>{t('application.json_output')}</Checkbox>
        </FormItem>
        <FormItem name="deep_thinking" valuePropName="checked" hidden={!(values?.deep_thinking || values?.features?.includes('thinking') || values?.features?.includes('thinking_only'))}>
          <Checkbox disabled={values?.features?.includes('thinking_only')}>{t('application.deep_thinking')}</Checkbox>
        </FormItem>
        <FormItem
          name="thinking_budget_tokens"
          label={t('application.thinking_budget_tokens')}
          hidden={!(values?.deep_thinking || values?.features?.includes('thinking') || values?.features?.includes('thinking_only'))}
          extra={<>{t('application.range')}: [{minThinkingBudgetTokens}, {t(`application.max_tokens`)}: {values?.max_tokens}]</>}
          dependencies={['max_tokens']}
          rules={[
            { required: values?.deep_thinking, message: t('common.pleaseEnter') },
            {
              validator: (_, value) => {
                const maxTokens = form.getFieldValue('max_tokens')
                const deep_thinking = values?.deep_thinking;
                if (deep_thinking && value !== undefined) {
                  if (value < minThinkingBudgetTokens) {
                    return Promise.reject(t('application.thinking_budget_tokens_min_error', { min: minThinkingBudgetTokens }))
                  }
                  if (maxTokens !== undefined && value > maxTokens) {
                    return Promise.reject(t('application.thinking_budget_tokens_max_error', { max: maxTokens }))
                  }
                }
                return Promise.resolve()
              }
            }
          ]}
        >
          <RbSlider
            step={1}
            min={minThinkingBudgetTokens}
            max={32000}
            isInput={true}
            disabled={!values?.deep_thinking}
          />
        </FormItem>
        {source === 'chat' && <FormItem name="label" hidden />}


        <div className="rb:text-[14px] rb:font-medium rb:text-gray-600 rb:mb-4">{t('application.parameterConfig')}</div>

        {configFields.map(item => (
          <FormItem
            key={item.key}
            name={item.key}
            label={t(`application.${item.key}`)}
            extra={<>{t(`application.${item.key}_desc`)} | {t('application.range')}: [{item.min}, {item.max}]</>}
            initialValue={item.defaultValue}
          >
            <RbSlider 
              max={item.max}
              step={item.step}
              min={item.min}
              isInput={true}
            />
          </FormItem>
        ))}
      </Form>
    </RbModal>
  );
});

export default ModelConfigModal;