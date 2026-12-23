import { useState, type KeyboardEvent } from 'react';
import { Alert, App, Button, Drawer, Flex, Form, Input, Radio, Tag } from 'antd';
import { isAxiosError } from 'axios';
import { useTranslation } from 'react-i18next';
import { createQaEntry, getQaEntry, updateQaEntry } from '@/api/qaEntries';
import type { QaContent, QaEntry } from '../../qaTypes';
import styles from './qa.module.css';

interface Props {
  kb: string;
  entry?: QaEntry;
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

const normalize = (value: string) => value.trim().toLowerCase();
const groupKeys = ['similar_questions', 'negative_questions'] as const;
type Group = typeof groupKeys[number];

export default function EntryEditor({ kb, entry, onClose, onSaved }: Props) {
  const { t } = useTranslation();
  const { modal, message } = App.useApp();
  const [snapshot, setSnapshot] = useState(entry);
  const [draft, setDraft] = useState(() => contentOf(entry));
  const [inputs, setInputs] = useState({ similar_questions: '', negative_questions: '' });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [conflict, setConflict] = useState(false);

  const change = (fields: Partial<QaContent>) => {
    setDraft(prev => ({ ...prev, ...fields }));
    setError('');
  };

  const close = () => {
    if (saving) return;
    if (Object.values(inputs).some(v => v.trim()) || JSON.stringify(draft) !== JSON.stringify(contentOf(snapshot))) {
      modal.confirm({
        title: t('knowledgeBase.qaLibrary.discard'),
        content: t('knowledgeBase.qaLibrary.discardHint'),
        okButtonProps: { danger: true },
        okText: t('knowledgeBase.qaLibrary.discardOk'),
        cancelText: t('knowledgeBase.qaLibrary.keepEditing'),
        onOk: onClose,
      });
    } else onClose();
  };

  const refreshVersion = async () => {
    if (!snapshot) return;
    setSaving(true);
    try {
      const latest = await getQaEntry(kb, snapshot.id);
      modal.confirm({
        title: t('knowledgeBase.qaLibrary.latest'),
        width: 560,
        content: (
          <div className={styles.compare}>
            <strong>{latest.standard_question}</strong>
            <p>{latest.standard_answer}</p>
            {groupKeys.map(key => <p key={key}>{t(`knowledgeBase.qaLibrary.${key}`)} · {latest[key].join(' / ') || '—'}</p>)}
            <p>{t(latest.is_enabled ? 'knowledgeBase.qaLibrary.enabled' : 'knowledgeBase.qaLibrary.disabled')}</p>
            <p>{t('knowledgeBase.qaLibrary.rebaseHint')}</p>
          </div>
        ),
        okText: t('knowledgeBase.qaLibrary.useDraft'),
        onOk: () => {
          setSnapshot(latest);
          setConflict(false);
          setError('');
        },
      });
    } catch {
      setError(t('knowledgeBase.qaLibrary.refreshFailed'));
    } finally {
      setSaving(false);
    }
  };

  const add = (group: Group) => {
    const value = inputs[group].trim();
    if (!value) return;
    const questions = [draft.standard_question, ...draft.similar_questions, ...draft.negative_questions];
    if (questions.some(q => normalize(q) === normalize(value))) {
      setError(t('knowledgeBase.qaLibrary.duplicate'));
      return;
    }
    change({ [group]: [...draft[group], value] });
    setInputs(prev => ({ ...prev, [group]: '' }));
  };

  const onEnter = (event: KeyboardEvent<HTMLInputElement>, group: Group) => {
    if (event.nativeEvent.isComposing) return;
    event.preventDefault();
    add(group);
  };

  const save = async () => {
    if (saving || conflict) return;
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
      if (value) data[key] = [...draft[key], value];
    }
    const questions = [data.standard_question, ...data.similar_questions, ...data.negative_questions];
    if (new Set(questions.map(normalize)).size !== questions.length) {
      setError(t('knowledgeBase.qaLibrary.duplicate'));
      return;
    }
    setSaving(true);
    try {
      const result = snapshot
        ? await updateQaEntry(kb, snapshot, data)
        : await createQaEntry(kb, data);
      message.success(t(result.is_enabled ? 'knowledgeBase.qaLibrary.savedIndexing' : 'common.saveSuccess'));
      onSaved(!snapshot);
    } catch (err) {
      if (isAxiosError(err) && err.response?.status === 409) {
        // 旧版本和重名都返回 409。以服务端行版本判断，避免依赖后端提示的语言。
        const latest = snapshot ? await getQaEntry(kb, snapshot.id).catch(() => null) : null;
        const stale = !!snapshot && latest?.row_version !== snapshot.row_version;
        setConflict(stale);
        setError(t(stale ? 'knowledgeBase.qaLibrary.stale' : 'knowledgeBase.qaLibrary.questionExists'));
      } else setError(t('knowledgeBase.qaLibrary.saveFailed'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Drawer
      open width={560} title={t(snapshot ? 'knowledgeBase.qaLibrary.edit' : 'knowledgeBase.qaLibrary.add')}
      onClose={close} maskClosable={!saving} keyboard={!saving} closable={!saving}
      footer={<Flex justify="flex-end" gap={12}>
        <Button disabled={saving} onClick={close}>{t('common.cancel')}</Button>
        <Button type="primary" loading={saving} disabled={conflict} onClick={save}>{t('common.save')}</Button>
      </Flex>}
    >
      <Form layout="vertical" disabled={saving} component="div">
        <Form.Item required label={t('knowledgeBase.qaLibrary.question')} htmlFor="qa-question">
          <Input id="qa-question" autoFocus showCount maxLength={200} value={draft.standard_question}
            placeholder={t('knowledgeBase.qaLibrary.questionHintInput')}
            onChange={e => change({ standard_question: e.target.value })} />
        </Form.Item>
        <Form.Item required label={t('knowledgeBase.qaLibrary.answer')} htmlFor="qa-answer">
          <Input.TextArea id="qa-answer" value={draft.standard_answer} autoSize={{ minRows: 5, maxRows: 12 }}
            placeholder={t('knowledgeBase.qaLibrary.answerHint')}
            onChange={e => change({ standard_answer: e.target.value })} />
        </Form.Item>
        {groupKeys.map(group => (
          <Form.Item key={group} label={t(`knowledgeBase.qaLibrary.${group}`)} htmlFor={group}>
            <Flex gap={8}>
              <Input id={group} value={inputs[group]}
                placeholder={t(`knowledgeBase.qaLibrary.${group}Hint`)}
                onChange={e => setInputs({ ...inputs, [group]: e.target.value })}
                onPressEnter={e => onEnter(e, group)} />
              <Button disabled={saving || !inputs[group].trim()} onClick={() => add(group)}>{t('knowledgeBase.qaLibrary.addPhrase')}</Button>
            </Flex>
            {draft[group].length > 0 && <div className={styles.editTags}>
              {draft[group].map(value => (
                <Tag closable={!saving} key={value} color={group === 'similar_questions' ? 'blue' : 'volcano'}
                  onClose={e => {
                    e.preventDefault();
                    change({ [group]: draft[group].filter(q => q !== value) });
                  }}>{value}</Tag>
              ))}
            </div>}
          </Form.Item>
        ))}
        <Form.Item label={t('knowledgeBase.qaLibrary.status')}>
          <Radio.Group value={draft.is_enabled} onChange={e => change({ is_enabled: e.target.value })}>
            <Radio value={true}>{t('common.enable')}</Radio>
            <Radio value={false}>{t('common.disable')}</Radio>
          </Radio.Group>
        </Form.Item>
        {(error || conflict) && <Alert type="warning" showIcon message={error || t('knowledgeBase.qaLibrary.stale')}
          action={conflict ? <Button size="small" onClick={refreshVersion}>{t('knowledgeBase.qaLibrary.compare')}</Button> : undefined} />}
      </Form>
    </Drawer>
  );
}
