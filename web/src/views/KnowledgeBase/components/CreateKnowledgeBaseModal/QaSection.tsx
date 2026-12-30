import { Form, Radio } from 'antd';
import { useTranslation } from 'react-i18next';

interface QaSectionProps {
  active: boolean;
}

/** Q&A library indexing configuration section in the create/edit knowledge base modal. */
export default function QaSection({ active }: QaSectionProps) {
  const { t } = useTranslation();
  return (
    <section hidden={!active} aria-label={t('knowledgeBase.qaLibrary.config')}>
      <h3 className="rb:mb-1.5 rb:text-base rb:font-semibold">
        {t('knowledgeBase.qaLibrary.config')}
      </h3>
      <p className="rb:mb-6 rb:text-xs rb:text-gray-600">
        {t('knowledgeBase.qaLibrary.configHint')}
      </p>
      <Form.Item
        name={['qa_config', 'index_mode']}
        rules={[{ required: true }]}
        layout="vertical"
        labelCol={{ span: 24 }}
        label={t('knowledgeBase.qaLibrary.indexMode')}
        extra={t('knowledgeBase.qaLibrary.indexHint')}
      >
        <Radio.Group
          optionType="button"
          buttonStyle="solid"
          options={[
            { label: t('knowledgeBase.qaLibrary.questionsOnly'), value: 'question_only' },
            { label: t('knowledgeBase.qaLibrary.withAnswer'), value: 'question_answer' },
          ]}
        />
      </Form.Item>
      <Form.Item
        name={['qa_config', 'question_index_mode']}
        rules={[{ required: true }]}
        layout="vertical"
        labelCol={{ span: 24 }}
        label={t('knowledgeBase.qaLibrary.questionMode')}
        extra={t('knowledgeBase.qaLibrary.questionHint')}
      >
        <Radio.Group
          optionType="button"
          buttonStyle="solid"
          options={[
            { label: t('knowledgeBase.qaLibrary.combined'), value: 'combined' },
            { label: t('knowledgeBase.qaLibrary.separate'), value: 'separate' },
          ]}
        />
      </Form.Item>
    </section>
  );
}
