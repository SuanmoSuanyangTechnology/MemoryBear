import { useState, type KeyboardEvent } from 'react';
import { Alert, App, Button, Flex, Form, Input, Radio, Tag } from 'antd';
import { useTranslation } from 'react-i18next';
import RbModal from '@/components/RbModal';
import { createQaEntry, updateQaEntry } from '@/api/qaEntries';
import type { QaContent, QaEntry } from '../../qaTypes';

interface EntryEditorProps {
  kb: string;
  entry?: QaEntry;
  canToggle?: boolean;
  onClose: () => void;
  onSaved: (created: boolean) => void;
}

const contentOf = (entry?: QaEntry): QaContent => ({
  standard_question: entry?.standard_question ?? '',
  standard_answer: entry?.standard_answer ?? '',
  similar_questions: entry?.similar_questions ?? [],
  negative_questions: entry?.negative_questions ?? [],
  is_enabled: entry?.is_enabled ?? true,
});

const groupKeys = ['similar_questions', 'negative_questions'] as const;
type Group = typeof groupKeys[number];
const editTagsClass = 'rb:mt-2! rb:[&_.ant-tag]:max-w-full rb:[&_.ant-tag]:m-0 rb:[&_.ant-tag]:whitespace-pre-wrap rb:[&_.ant-tag]:[overflow-wrap:anywhere]';

/** Q&A entry create/edit modal with phrase tags and unsaved-changes confirmation. */
export default function EntryEditor({ kb, entry, canToggle = true, onClose, onSaved }: EntryEditorProps) {
  const { t } = useTranslation();
  const { modal, message } = App.useApp();
  const [draft, setDraft] = useState(() => contentOf(entry));
  const [inputs, setInputs] = useState({ similar_questions: '', negative_questions: '' });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  const change = (fields: Partial<QaContent>) => {
    setDraft(prev => ({ ...prev, ...fields }));
    setError('');
  };

  const close = () => {
    if (saving) return;
    const dirty = Object.values(inputs).some(v => v.trim())
      || JSON.stringify(draft) !== JSON.stringify(contentOf(entry));
    if (!dirty) {
      onClose();
      return;
    }
    modal.confirm({
      title: t('knowledgeBase.qaLibrary.discard'),
      content: t('knowledgeBase.qaLibrary.discardHint'),
      okButtonProps: { danger: true },
      okText: t('knowledgeBase.qaLibrary.discardOk'),
      cancelText: t('knowledgeBase.qaLibrary.keepEditing'),
      onOk: onClose,
    });
  };

  const add = (group: Group) => {
    const value = inputs[group].trim();
    if (!value) return;
    if (!draft[group].includes(value)) change({ [group]: [...draft[group], value] });
    setInputs(prev => ({ ...prev, [group]: '' }));
  };

  const onEnter = (event: KeyboardEvent<HTMLInputElement>, group: Group) => {
    if (event.nativeEvent.isComposing) return;
    event.preventDefault();
    add(group);
  };

  const save = () => {
    if (saving) return;
    const data = {
      ...draft,
      standard_question: draft.standard_question.trim(),
      standard_answer: draft.standard_answer.trim(),
    };
    if (!data.standard_question || !data.standard_answer) {
      setError(t('knowledgeBase.qaLibrary.required'));
      return;
    }
    // 保存时也接收尚未按回车的最后一个问法。
    for (const key of groupKeys) {
      const value = inputs[key].trim();
      if (value && !draft[key].includes(value)) data[key] = [...draft[key], value];
    }
    setSaving(true);
    // 已导入的长问题在只改答案或问法时无需重新提交；无权启停时不提交状态字段。
    const stripStatus = <T extends object>(value: T): T => {
      const copy = { ...value };
      delete (copy as { is_enabled?: boolean }).is_enabled;
      return copy;
    };
    const { standard_question, ...rest } = data;
    const body = entry && standard_question === entry.standard_question ? rest : data;
    const request = entry
      ? updateQaEntry(kb, entry.id, canToggle ? body : stripStatus(body))
      : createQaEntry(kb, canToggle ? data : stripStatus(data));
    request
      .then(() => {
        message.success(
          t(entry ? 'knowledgeBase.qaLibrary.updated' : 'knowledgeBase.qaLibrary.created'),
        );
        onSaved(!entry);
      })
      .catch(() => setError(t('knowledgeBase.qaLibrary.saveFailed')))
      .finally(() => setSaving(false));
  };

  return (
    <RbModal
      open
      centered
      width={600}
      title={t(entry ? 'knowledgeBase.qaLibrary.edit' : 'knowledgeBase.qaLibrary.add')}
      keyboard={!saving}
      closable={!saving}
      onCancel={close}
      okText={t('common.save')}
      cancelText={t('common.cancel')}
      onOk={save}
      confirmLoading={saving}
      cancelButtonProps={{ disabled: saving }}
      styles={{ body: { maxHeight: 'calc(100dvh - 180px)', overflowY: 'auto', paddingRight: 4 } }}
    >
      <Form layout="vertical" disabled={saving} component="div">
        {error && <Alert type="warning" showIcon message={error} />}
        <Form.Item
          required
          label={t('knowledgeBase.qaLibrary.question')}
          htmlFor="qa-question"
        >
          <Input
            id="qa-question"
            autoFocus
            maxLength={200}
            value={draft.standard_question}
            placeholder={t('knowledgeBase.qaLibrary.questionHintInput')}
            onChange={e => change({ standard_question: e.target.value })}
          />
        </Form.Item>
        <Form.Item
          required
          label={t('knowledgeBase.qaLibrary.answer')}
          htmlFor="qa-answer"
        >
          <Input.TextArea
            id="qa-answer"
            value={draft.standard_answer}
            rows={4}
            placeholder={t('knowledgeBase.qaLibrary.answerHint')}
            onChange={e => change({ standard_answer: e.target.value })}
          />
        </Form.Item>
        {groupKeys.map(group => (
          <Form.Item
            key={group}
            label={t(`knowledgeBase.qaLibrary.${group}`) + t('knowledgeBase.qaLibrary.optional')}
            htmlFor={group}
          >
            <Flex gap={8}>
              <Input
                id={group}
                value={inputs[group]}
                placeholder={t(`knowledgeBase.qaLibrary.${group}Hint`)}
                onChange={e => setInputs({ ...inputs, [group]: e.target.value })}
                onPressEnter={e => onEnter(e, group)}
              />
              <Button
                disabled={saving || !inputs[group].trim()}
                onClick={() => add(group)}
              >
                {t('knowledgeBase.qaLibrary.addPhrase')}
              </Button>
            </Flex>
            {draft[group].length > 0 && (
              <Flex wrap align="center" gap={8} className={editTagsClass}>
                {draft[group].map(value => (
                  <Tag
                    closable={!saving}
                    key={value}
                    color={group === 'similar_questions' ? 'blue' : 'volcano'}
                    onClose={e => {
                      e.preventDefault();
                      change({ [group]: draft[group].filter(q => q !== value) });
                    }}
                  >
                    {value}
                  </Tag>
                ))}
              </Flex>
            )}
          </Form.Item>
        ))}
        <Form.Item label={t('knowledgeBase.qaLibrary.status')}>
          <Radio.Group
            value={draft.is_enabled}
            disabled={!canToggle}
            onChange={e => change({ is_enabled: e.target.value })}
          >
            <Radio value={true}>{t('common.enable')}</Radio>
            <Radio value={false}>{t('knowledgeBase.qaLibrary.disable')}</Radio>
          </Radio.Group>
        </Form.Item>
      </Form>
    </RbModal>
  );
}
