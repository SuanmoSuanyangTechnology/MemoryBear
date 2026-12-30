import { Alert, Button, Flex, Form, Spin } from 'antd';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import ModelSelect from '@/components/ModelSelect';
import { availableId, type KnowledgeModel } from '../modelOptions';
import { horizontalClassNames } from './CreateKnowledgeBaseModal/constants';

interface OptionsLoadingProps {
  failed: boolean;
  retry: () => void;
}

interface KnowledgeModelFieldProps {
  name: string | string[];
  label: ReactNode;
  title: string;
  options: KnowledgeModel[];
  required?: boolean;
  hint?: ReactNode;
  disabled?: boolean;
  inheritedId?: string | null;
  onChange?: (value?: string) => void;
}

/** Loading/failure placeholder for knowledge-base model option lists. */
export function OptionsLoading({ failed, retry }: OptionsLoadingProps) {
  const { t } = useTranslation();
  return failed ? (
    <Alert type="error" showIcon message={t('knowledgeBase.modelsLoadFailed')}
      action={<Button size="small" onClick={retry}>{t('knowledgeBase.retryOptions')}</Button>} />
  ) : <Flex justify="center" className="rb:py-10!"><Spin /></Flex>;
}

/** Form.Item wrapper for a knowledge-base model select with availability validation and inherited placeholder. */
export default function KnowledgeModelField({
  name, label, title, options, required, inheritedId, onChange, hint, disabled,
}: KnowledgeModelFieldProps) {
  const { t } = useTranslation();
  const value = Form.useWatch(name);
  const inherited = options.find(item => item.id === inheritedId);
  const unavailable = Boolean(value && !availableId(options, value));
  const select = t('knowledgeBase.createModal.selectModel', { title });
  const invalid = t('knowledgeBase.modelUnavailable');
  const empty = t('knowledgeBase.noModelOptions', { title });
  const placeholder = inherited
    ? t('knowledgeBase.inheritedModel', { name: inherited.display_name || inherited.name })
    : options.length ? select : empty;

  return (
    <Form.Item
      name={name}
      label={label}
      extra={hint}
      className={clsx(horizontalClassNames, 'rb:max-lg:[&_.ant-form-item-row]:flex-col! rb:max-lg:[&_.ant-col]:max-w-full! rb:max-lg:[&_.ant-col]:flex-auto!')}
      rules={[
        { required: required && !inherited, message: options.length ? select : empty },
        { validator: (_, id) => !id || availableId(options, id) ? Promise.resolve() : Promise.reject(new Error(invalid)) },
      ]}
    >
      <ModelSelect
        isAutoFetch={false}
        fetchMissingModel={false}
        initialData={options.map(item => ({ ...item, display_name: item.display_name || undefined, logo: item.logo || '' }))}
        className={inherited ? 'rb:[&_.ant-select-selection-placeholder]:text-gray-700!' : undefined}
        placeholder={placeholder}
        notFoundContent={empty}
        disabled={disabled || (!options.length && !value)}
        allowClear={!required || Boolean(inherited)}
        onChange={onChange}
        {...(unavailable ? { status: 'error', labelRender: () => invalid } : {})}
      />
    </Form.Item>
  );
}
