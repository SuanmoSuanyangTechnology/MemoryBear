import { useEffect, useState } from 'react'
import { Alert, App, Button, Input, Modal, Spin } from 'antd'
import { PlusOutlined, SearchOutlined } from '@ant-design/icons'
import { useTranslation } from 'react-i18next'
import {
  addManagedChunk,
  editManagedChunk,
  readManagedChunk,
  removeManagedChunk,
  type ChunkContent,
  type DocumentChunkView,
} from '@/api/knowledgeBaseChunk'
import type { V1DocumentsItem } from '../../typesDocumentV1'
import ChunkCard from './ChunkCard'
import ChunkEditor, { type ChunkEdit } from './ChunkEditor'
import useDocumentChunks, { chunkBody } from './useDocumentChunks'
import styles from './DocumentPreviewDrawer.module.css'

interface ParentPreview {
  id: string
  chunk?: DocumentChunkView
  failed?: boolean
}

export default function DocumentChunks({ doc, onChanged }: {
  doc: V1DocumentsItem
  onChanged: () => void
}) {
  const { t } = useTranslation()
  const { modal, message } = App.useApp()
  const [input, setInput] = useState('')
  const [editor, setEditor] = useState<ChunkEdit>()
  const [parent, setParent] = useState<ParentPreview>()
  const [parentRetries, retryParent] = useState(0)
  const readable = doc.run === 0 && doc.progress === 1
  const list = useDocumentChunks(doc, input, readable, onChanged)
  const parentId = readable ? parent?.id : undefined
  const text = (key: string, opts = {}) => t(`knowledgeBase.documentDrawer.${key}`, opts)

  useEffect(() => {
    if (!parentId) return
    const controller = new AbortController()
    readManagedChunk(doc.kb_id, doc.id, parentId, controller.signal)
      .then((chunk) => {
        if (!controller.signal.aborted) setParent({ id: parentId, chunk })
      })
      .catch(() => {
        if (!controller.signal.aborted) setParent({ id: parentId, failed: true })
      })
    return () => controller.abort()
  }, [parentId, doc.id, doc.kb_id, parentRetries])

  function refresh() {
    list.reload()
    onChanged()
  }

  async function save(content: ChunkContent) {
    if (!editor) return
    const updated = editor.chunk
      ? await editManagedChunk(doc.kb_id, doc.id, editor.chunk.chunk_id, content)
      : await addManagedChunk(doc.kb_id, doc.id, {
          content,
          chunk_type: editor.parentId ? 'child' : typeof content === 'string' ? 'chunk' : 'qa',
          parent_id: editor.parentId,
        })
    setParent((current) => current?.id === updated.chunk_id ? { id: current.id, chunk: updated } : current)
    setEditor(undefined)
    refresh()
    message.success(t('common.saveSuccess'))
  }

  function remove(chunk: DocumentChunkView, index: number) {
    modal.confirm({
      title: chunk.chunk_type === 'parent' ? text('deleteParent') : text('deleteChunk', { index }),
      content: text('confirmDelete'),
      okButtonProps: { danger: true },
      onOk: async () => {
        await removeManagedChunk(doc.kb_id, doc.id, chunk.chunk_id)
        setParent((current) => current?.id === chunk.chunk_id ? undefined : current)
        refresh()
      },
    })
  }

  const defaultQA = doc.parser_id === 'qa'
    || doc.processing_configuration?.parsing.document_kind === 'qa'
  return (
    <section aria-label={text('chunks')}>
      <div className={styles.sectionHead}>
        <h3>{text('chunks')}</h3>
        {readable && !list.busy && !list.failed && (
          <span className={styles.count}>
            {text(doc.parent_child_mode ? 'parentCount' : 'count', { count: list.total })}
          </span>
        )}
        {readable && !doc.parent_child_mode && (
          <Button type="link" size="small" icon={<PlusOutlined />} onClick={() => setEditor({})}>
            {text('add')}
          </Button>
        )}
      </div>
      {!readable ? <p className={styles.feedback}>{text('notReady')}</p> : <>
        <Input
          allowClear value={input} onChange={(e) => setInput(e.target.value)}
          prefix={<SearchOutlined />} aria-label={text('search')}
          placeholder={text('search')} className={styles.search}
        />
        {list.failed && <Alert
          type="error" message={t('common.loadFailed')}
          action={<Button size="small" onClick={list.retry}>{t('knowledgeBase.retry')}</Button>}
        />}
        {list.cards.map(({ chunk, parent: group }, index) => (
          <ChunkCard
            key={chunk.chunk_id} chunk={chunk} index={index + 1}
            parentId={group?.chunk_id ?? chunk.parent_id}
            onParent={(id) => setParent({ id })}
            onEdit={() => setEditor({ chunk })}
            onDelete={() => remove(chunk, index + 1)}
          />
        ))}
        {list.busy && <div className={styles.feedback}><Spin size="small" /></div>}
        {!list.cards.length && !list.busy && !list.failed && (
          <p className={styles.feedback}>{text(list.keyword ? 'noMatches' : 'noChunks')}</p>
        )}
        {list.hasMore && !list.busy && !list.failed && (
          <Button block onClick={list.next}>{text('more')}</Button>
        )}
      </>}
      {parentId && parent && (
        <Modal
          title={text('parent')} open onCancel={() => setParent(undefined)}
          footer={[
            <Button key="close" onClick={() => setParent(undefined)}>{text('dismiss')}</Button>,
            <Button
              key="add" type="primary" disabled={!parent.chunk}
              icon={<PlusOutlined />} onClick={() => setEditor({ parentId })}
            >
              {text('addChild')}
            </Button>,
          ]}
        >
          <p className={styles.parentHeading}><code>{parentId}</code></p>
          {parent.chunk ? <p className={styles.parentBody}>{chunkBody(parent.chunk)}</p>
            : parent.failed ? <Alert
                type="error" message={t('common.loadFailed')}
                action={<Button size="small" onClick={() => {
                  setParent({ id: parentId })
                  retryParent((value) => value + 1)
                }}>{t('knowledgeBase.retry')}</Button>}
              /> : <Spin />}
        </Modal>
      )}
      {readable && editor && (
        <ChunkEditor
          edit={editor} defaultQA={defaultQA}
          allowQA={!doc.parent_child_mode && (doc.processing_configuration?.qa?.questions_per_chunk ?? 0) > 0}
          onClose={() => setEditor(undefined)} onSave={save}
        />
      )}
    </section>
  )
}
