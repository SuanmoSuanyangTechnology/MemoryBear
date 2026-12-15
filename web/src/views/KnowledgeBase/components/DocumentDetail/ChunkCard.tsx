import { useState } from 'react'
import { Button, Tooltip } from 'antd'
import { BranchesOutlined, DeleteOutlined, EditOutlined } from '@ant-design/icons'
import { useTranslation } from 'react-i18next'
import type { DocumentChunkView } from '@/api/knowledgeBaseChunk'
import { chunkBody } from './useDocumentChunks'
import styles from './DocumentPreviewDrawer.module.css'

interface Props {
  chunk: DocumentChunkView
  parentId?: string | null
  index: number
  onEdit: () => void
  onDelete: () => void
  onParent: (id: string) => void
}

export default function ChunkCard({ chunk, parentId, index, onEdit, onDelete, onParent }: Props) {
  const { t } = useTranslation()
  const [expanded, setExpanded] = useState(false)
  const text = (key: string) => t(`knowledgeBase.documentDrawer.${key}`, { index })
  const isParent = chunk.chunk_type === 'parent'
  const qa = chunk.chunk_type === 'qa'
  const syncing = chunk.index_status === 'pending' || chunk.index_status === 'indexing'
  return (
    <article className={styles.card}>
      <div className={styles.cardHead}>
        <span className={styles.badge}>{text(qa ? 'qaSegment' : isParent ? 'parentSegment' : 'segment')}</span>
        <div className={styles.cardTools}>
          {parentId && (
            <Tooltip title={text('parent')}>
              <Button
                type="text" size="small" icon={<BranchesOutlined />}
                aria-label={text('viewParent')} onClick={() => onParent(parentId)}
              />
            </Tooltip>
          )}
          <Tooltip title={t('common.edit')}>
            <Button
              type="text" size="small" icon={<EditOutlined />}
              aria-label={text(qa ? 'editQa' : isParent ? 'editParent' : 'editSegment')} onClick={onEdit}
            />
          </Tooltip>
          <Tooltip title={t('common.delete')}>
            <Button
              type="text" size="small" icon={<DeleteOutlined />}
              aria-label={text(qa ? 'deleteQa' : isParent ? 'deleteParent' : 'deleteChunk')} onClick={onDelete}
            />
          </Tooltip>
        </div>
      </div>
      {qa ? (
        <div className={styles.qaPair}>
          <div className={styles.qaRow}>
            <span className={styles.questionLabel}>{text('questionLabel')}</span>
            <strong>{chunk.question ?? chunk.content}</strong>
          </div>
          <div className={styles.qaRow}>
            <span className={styles.answerLabel}>{text('answerLabel')}</span>
            <div>{chunk.answer || text('emptyAnswer')}</div>
          </div>
        </div>
      ) : <p className={expanded ? styles.fullText : styles.clampedText}>{chunkBody(chunk)}</p>}
      <div className={styles.cardFoot}>
        {!qa && (
          <button type="button" aria-expanded={expanded} onClick={() => setExpanded((open) => !open)}>
            {text(expanded ? 'collapse' : 'expand')}
          </button>
        )}
        <span title={chunk.chunk_id}>ID: {chunk.chunk_id}</span>
      </div>
      {syncing && <div className={styles.indexStatus}>{text('indexing')}</div>}
      {chunk.index_status === 'failed' && <div role="status" className={styles.indexStatus}>
        {text('indexFailed')}
      </div>}
    </article>
  )
}
