import { useState } from 'react'
import { Alert, Input, Modal, Segmented } from 'antd'
import { useTranslation } from 'react-i18next'
import type { ChunkContent, DocumentChunkView } from '@/api/knowledgeBaseChunk'
import styles from './DocumentPreviewDrawer.module.css'

export interface ChunkEdit {
  chunk?: DocumentChunkView
  parentId?: string
  requestId?: string
}

interface Props {
  edit: ChunkEdit
  defaultQA: boolean
  allowQA: boolean
  onClose: () => void
  onSave: (content: ChunkContent) => Promise<void>
}

export default function ChunkEditor({ edit, defaultQA, allowQA, onClose, onSave }: Props) {
  const { t } = useTranslation()
  const text = (key: string) => t('knowledgeBase.documentDrawer.' + key)
  const [qa, setQA] = useState(edit.chunk ? edit.chunk.chunk_type === 'qa' : defaultQA)
  const [content, setContent] = useState(edit.chunk?.content ?? '')
  const [question, setQuestion] = useState(edit.chunk?.question ?? (edit.chunk?.chunk_type === 'qa' ? edit.chunk.content : ''))
  const [answer, setAnswer] = useState(edit.chunk?.answer ?? '')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  async function save() {
    setSaving(true)
    setError('')
    try {
      await onSave(qa ? { question, answer } : content)
    } catch (failure) {
      const body = (failure as { response?: { data?: { msg?: unknown } }; msg?: unknown })?.response
        ?.data ?? failure as { msg?: unknown }
      setError(typeof body?.msg === 'string' ? body.msg : text('saveFailed'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <Modal
      open
      title={text(qa ? (edit.chunk ? 'editQaTitle' : 'addQa') : edit.chunk ? 'editChunk' : edit.parentId ? 'addChild' : 'addChunk')}
      onCancel={saving ? undefined : onClose}
      closable={!saving}
      maskClosable={!saving}
      keyboard={!saving}
      onOk={save}
      confirmLoading={saving}
      okText={t('common.save')}
      okButtonProps={{ disabled: qa ? !question.trim() : !content.trim() }}
    >
      {error && <Alert type="error" showIcon message={error} />}
      {!edit.chunk && allowQA && !defaultQA && (
        <Segmented
          className={styles.editorMode} value={qa ? 'qa' : 'text'}
          options={[{ label: text('plainText'), value: 'text' }, { label: text('qa'), value: 'qa' }]}
          onChange={(value) => setQA(value === 'qa')}
        />
      )}
      {qa ? (
        <div className={styles.qaInputs}>
          <label>
            {text('question')}
            <Input.TextArea autoFocus value={question} onChange={(e) => setQuestion(e.target.value)} rows={2} />
          </label>
          <label>
            {text('answer')}
            <Input.TextArea value={answer} onChange={(e) => setAnswer(e.target.value)} rows={5} />
          </label>
        </div>
      ) : (
        <Input.TextArea
          autoFocus aria-label={text('content')} placeholder={text('content')}
          value={content} onChange={(e) => setContent(e.target.value)} rows={7}
        />
      )}
    </Modal>
  )
}
