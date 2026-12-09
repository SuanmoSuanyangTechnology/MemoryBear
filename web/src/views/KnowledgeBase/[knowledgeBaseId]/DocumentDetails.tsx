import { Button, Flex } from 'antd'
import { useTranslation } from 'react-i18next'
import { useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import type { BreadcrumbPath } from '@/hooks/useBreadcrumbManager'
import DocumentPreviewDrawer from '../components/DocumentDetail/DocumentPreviewDrawer'

export default function DocumentDetails() {
  const { t } = useTranslation()
  const { knowledgeBaseId } = useParams<{ knowledgeBaseId: string }>()
  const [query] = useSearchParams()
  const location = useLocation()
  const navigate = useNavigate()
  const state = location.state as { documentId?: string; breadcrumbPath?: BreadcrumbPath } | null
  const documentId = state?.documentId ?? query.get('documentId')

  function close() {
    if (!knowledgeBaseId) {
      navigate('/knowledge-base', { replace: true })
      return
    }
    // Chat and Wiki citations still open this URL directly.
    navigate(`/knowledge-base/${knowledgeBaseId}/private`, {
      replace: true,
      state: {
        fromKnowledgeBaseList: true,
        knowledgeBaseFolderPath: state?.breadcrumbPath?.knowledgeBaseFolderPath,
        resetToRoot: true,
      },
    })
  }

  if (!documentId || !knowledgeBaseId) {
    return <Flex align="center" justify="center" vertical gap={16} className="rb:h-full">
      <p>{t('knowledgeBase.documentIdRequired')}</p>
      <Button onClick={close}>{t('common.back')}</Button>
    </Flex>
  }
  return <DocumentPreviewDrawer
    key={documentId} knowledgeId={knowledgeBaseId} documentId={documentId}
    onClose={close} onChanged={() => undefined}
  />
}
