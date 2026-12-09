import { useEffect, useState } from 'react'
import { Alert, Button, Spin } from 'antd'
import { useTranslation } from 'react-i18next'
import { FileViewer } from '@open-file-viewer/react'
import {
  audioPlugin,
  imagePlugin,
  officePlugin,
  pdfPlugin,
  textPlugin,
  videoPlugin,
  type PdfPluginOptions,
  type PreviewToolbarOptions,
} from '@open-file-viewer/core'
import '@open-file-viewer/core/style.css'
import workerSrc from 'pdfjs-dist/build/pdf.worker.min.mjs?url'
import legacyWorkerSrc from 'pdfjs-dist/legacy/build/pdf.worker.min.mjs?url'
import { request } from '@/utils/request'
import styles from './DocumentPreview.module.css'

const assets = new URL('assets/pdfjs/', document.baseURI).href
const pdf: PdfPluginOptions = {
  workerSrc,
  legacyWorkerSrc,
  cMapUrl: assets + 'cmaps/',
  standardFontDataUrl: assets + 'standard_fonts/',
  cMapPacked: true,
  useFetchData: true,
  webFallbackScripts: 'never',
}
const plugins = [
  pdfPlugin(pdf),
  officePlugin({ pdf, docx: { renderAltChunks: false } }),
  imagePlugin(),
  audioPlugin(),
  videoPlugin(),
  textPlugin(),
]
const toolbar: PreviewToolbarOptions = {
  zoom: true,
  rotate: false,
  download: false,
  fullscreen: false,
  print: false,
  search: false,
  order: ['zoom-out', 'zoom-reset', 'zoom-in'],
}

interface Props {
  fileId: string
  fileName: string
  onDownload: () => void
}

export default function DocumentPreview({ fileId, fileName, onDownload }: Props) {
  const { t, i18n } = useTranslation()
  const [file, setFile] = useState<File>()
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    setFile(undefined)
    setFailed(false)
    // 文件接口按当前用户鉴权。SDK 只收到本地 File，格式识别使用原文件名。
    request
      .get<Blob>(
        `/files/${encodeURIComponent(fileId)}`,
        { original: true },
        { responseType: 'blob', signal: controller.signal },
      )
      .then((blob) => {
        if (!controller.signal.aborted) setFile(new File([blob], fileName, { type: blob.type }))
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true)
      })
    return () => controller.abort()
  }, [fileId, fileName, retry])

  if (failed)
    return (
      <div className={styles.feedback}>
        <Alert
          type="error"
          showIcon
          message={t('knowledgeBase.previewFailed')}
          action={
            <>
              <Button size="small" onClick={() => setRetry((n) => n + 1)}>
                {t('knowledgeBase.retry')}
              </Button>
              <Button type="link" size="small" onClick={onDownload}>
                {t('knowledgeBase.documentDrawer.download')}
              </Button>
            </>
          }
        />
      </div>
    )
  if (!file)
    return (
      <div className={styles.feedback}>
        <Spin aria-label={t('knowledgeBase.loadingPreview')} />
      </div>
    )
  return (
    <FileViewer
      className={styles.viewer}
      width="100%"
      height="100%"
      file={file}
      plugins={plugins}
      toolbar={toolbar}
      fit="width"
      fallback="download"
      theme="light"
      locale={i18n.language.toLowerCase().startsWith('zh') ? 'zh-CN' : 'en-US'}
    />
  )
}
