import { lazy, Suspense, useCallback, useEffect, useState } from 'react'
import { Alert, App, Button, Divider, Drawer, Spin, Switch } from 'antd'
import {
  CloseOutlined,
  DownloadOutlined,
  FileExcelOutlined,
  FileImageOutlined,
  FilePdfOutlined,
  FilePptOutlined,
  FileTextOutlined,
  FileWordOutlined,
} from '@ant-design/icons'
import { useTranslation } from 'react-i18next'
import { downloadFile, updateDocument } from '@/api/knowledgeBase'
import { getDocumentDetailV1 } from '@/api/knowledgeBaseDocument'
import { formatDateTime, formatFileSize } from '@/utils/format'
import type { V1DocumentsItem } from '../../typesDocumentV1'
import DocumentMetadata from '../DocumentMetadata'
import DocumentChunks from './DocumentChunks'
import styles from './DocumentPreviewDrawer.module.css'

const DocumentPreview = lazy(() => import('@/components/DocumentPreview'))


function fileIcon(ext: string) {
  if (ext === 'pdf') return <FilePdfOutlined />
  if (['doc', 'docx'].includes(ext)) return <FileWordOutlined />
  if (['csv', 'xls', 'xlsx'].includes(ext)) return <FileExcelOutlined />
  if (['ppt', 'pptx'].includes(ext)) return <FilePptOutlined />
  if (['png', 'jpg', 'jpeg', 'gif', 'webp'].includes(ext)) return <FileImageOutlined />
  return <FileTextOutlined />
}

function processingPhase(doc: V1DocumentsItem) {
  if (doc.run === 2) return 'cancelled'
  if (doc.progress < 0) return 'failed'
  if (doc.run === 0 && doc.progress === 1) return 'ready'
  return doc.run === 1 || doc.progress > 0 ? 'processing' : 'pending'
}

interface Props {
  knowledgeId: string
  documentId: string
  onClose: () => void
  onChanged: () => void
}

export default function DocumentPreviewDrawer({ knowledgeId, documentId, onClose, onChanged }: Props) {
  const { t } = useTranslation()
  const { message } = App.useApp()
  const [doc, setDoc] = useState<V1DocumentsItem>()
  const [failed, setFailed] = useState(false)
  const [revision, setRevision] = useState(0)
  const [toggling, setToggling] = useState(false)
  const [downloading, setDownloading] = useState(false)
  const [exporting, setExporting] = useState(false)
  const reload = useCallback(() => setRevision((n) => n + 1), [])
  const onChunksChanged = useCallback(() => {
    reload()
    onChanged()
  }, [reload, onChanged])

  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    const read = async () => {
      try {
        const next = await getDocumentDetailV1(documentId, controller.signal)
        if (controller.signal.aborted) return
        if (next.kb_id !== knowledgeId) {
          setDoc(undefined)
          setFailed(true)
          return
        }
        setDoc(next)
        setFailed(false)
        if (['processing', 'pending'].includes(processingPhase(next))) {
          timer = setTimeout(read, 2500)
        }
      } catch {
        if (!controller.signal.aborted) {
          setFailed(true)
          setDoc(undefined)
        }
      }
    }
    void read()
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [documentId, knowledgeId, revision])

  async function toggle(enabled: boolean) {
    setToggling(true)
    try {
      await updateDocument(documentId, { status: enabled ? 1 : 0 })
      setDoc((current) => current && { ...current, status: enabled ? 1 : 0 })
      onChanged()
      reload()
    } catch {
      message.error(t('knowledgeBase.documentDrawer.toggleError'))
    } finally {
      setToggling(false)
    }
  }

  async function exportQa() {
    if (!doc?.file_id) return
    setExporting(true)
    try {
      const extension = /^(xls|xlsx)$/.test(ext) ? 'xlsx' : 'csv'
      await downloadFile(doc.file_id, doc.file_name.replace(/\.[^.]*$/, '') + '.' + extension, false)
    } catch {
      message.error(t('knowledgeBase.documentDrawer.exportFailed'))
    } finally {
      setExporting(false)
    }
  }

  async function download() {
    if (!doc?.file_id) return
    setDownloading(true)
    try {
      await downloadFile(doc.file_id, doc.file_name, true)
    } catch {
      message.error(t('knowledgeBase.documentDrawer.downloadError'))
    } finally {
      setDownloading(false)
    }
  }

  const ext =
    doc?.file_ext?.replace(/^\./, '').toLowerCase() ||
    doc?.file_name.split('.').pop()?.toLowerCase() ||
    ''
  const phase = doc && processingPhase(doc)
  const isQa = doc?.parser_id === 'qa' || doc?.processing_configuration?.parsing.document_kind === 'qa'
  const title = doc?.file_name || t('knowledgeBase.documentDetails')
  const key = (name: string) => t('knowledgeBase.documentDrawer.' + name)
  const rows = doc && [
    { label: key('fileName'), value: doc.file_name, wide: true },
    { label: key('id'), value: doc.id, mono: true },
    {
      label: key('fileType'),
      value: <span className={styles.fileType}>{ext.toUpperCase() || '—'}</span>,
    },
    { label: t('knowledgeBase.fileSize'), value: formatFileSize(doc.file_size) },
    {
      label: key('folder'),
      value: doc.file_folder?.id === knowledgeId ? key('rootFolder') : doc.file_folder?.name || '—',
    },
    {
      label: t('knowledgeBase.status'),
      value: (
        <span className={styles.status} data-phase={phase}>
          {phase === 'ready'
            ? key('ready')
            : key(phase ?? 'pending')}
        </span>
      ),
    },
    { label: key(isQa ? 'qaTotal' : 'chunkCount'), value: doc.chunk_num },
    {
      label: t('knowledgeBase.created_at'),
      value: formatDateTime(doc.created_at, 'YYYY-MM-DD HH:mm:ss') || '—',
      wide: true,
    },
  ]

  return (
    <Drawer
      open
      onClose={onClose}
      width="min(1180px, 100vw)"
      closable={false}
      title={title}
      aria-label={title}
      rootClassName={styles.drawer}
      styles={{ body: { padding: 0, overflow: 'hidden' }, header: { display: 'none' } }}
    >
      <div className={styles.shell}>
        <header className={styles.header}>
          <div className={styles.fileIcon} data-ext={ext}>
            {fileIcon(ext)}
          </div>
          <h2 title={title}>{title}</h2>
          {doc && (
            <>
              <Switch
                aria-label={key('enableDocument')}
                checked={doc.status === 1}
                loading={toggling}
                checkedChildren={t('common.enable')}
                unCheckedChildren={key('disabled')}
                onChange={toggle}
              />
              {isQa && <Button
                className={styles.download}
                icon={<DownloadOutlined />}
                loading={exporting}
                disabled={!doc.file_id || phase !== 'ready'}
                onClick={exportQa}
              >
                {key('exportQa')}
              </Button>}
              <Button
                className={styles.download}
                icon={<DownloadOutlined />}
                loading={downloading}
                disabled={!doc.file_id}
                onClick={download}
                aria-label={key('download')}
              >
                <span>{key('download')}</span>
              </Button>
            </>
          )}
          <Divider type="vertical" />
          <Button type="text" icon={<CloseOutlined />} aria-label={key('close')} onClick={onClose} />
        </header>
        {failed && (
          <Alert
            type="error"
            showIcon
            message={t('common.loadFailed')}
            action={
              <Button size="small" onClick={reload}>
                {t('knowledgeBase.retry')}
              </Button>
            }
          />
        )}
        {!doc && !failed && (
          <div className={styles.loading}>
            <Spin />
          </div>
        )}
        {doc && (
          <div className={styles.main}>
            <section className={styles.preview} aria-label={key('sourcePreview')}>
              <Suspense
                fallback={
                  <div className={styles.loading}>
                    <Spin />
                  </div>
                }
              >
                {doc.file_id ? (
                  <DocumentPreview fileId={doc.file_id} fileName={doc.file_name} onDownload={download} />
                ) : <Alert type="warning" message={key('sourceUnavailable')} />}
              </Suspense>
            </section>
            <aside className={styles.details} aria-label={t('knowledgeBase.documentDetails')}>
              <section className={styles.section}>
                <div className={styles.sectionHead}>
                  <h3>{key('basicInfo')}</h3>
                </div>
                <dl className={styles.infoGrid}>
                  {rows?.map((row) => (
                    <div key={row.label} className={row.wide ? styles.wide : undefined}>
                      <dt>{row.label}</dt>
                      <dd className={row.mono ? styles.mono : undefined}>{row.value}</dd>
                    </div>
                  ))}
                </dl>
              </section>
              <section className={styles.section}>
                <DocumentMetadata documentId={documentId} knowledgeBaseId={knowledgeId} />
              </section>
              <DocumentChunks doc={doc} onChanged={onChunksChanged} />
            </aside>
          </div>
        )}
      </div>
    </Drawer>
  )
}
