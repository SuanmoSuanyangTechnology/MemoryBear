/** Perceptual memory preview drawer: opened via ref, renders the file preview and full metadata. */
import { forwardRef, useImperativeHandle, useState } from 'react'
import { Button, Flex } from 'antd'
import { CloseOutlined } from '@ant-design/icons'
import { useTranslation } from 'react-i18next'

import RbDrawer from '@/components/RbDrawer'
import PerceptualPreviewContent from './PerceptualPreviewContent'
import { openFileInNewTab, getSafeFilePath } from '../utils'
import type { PerceptualTimelineRecord } from '../types'

/** Drawer methods exposed to the parent page. */
export interface PerceptualPreviewDrawerRef {
  handleOpen: (record: PerceptualTimelineRecord) => void
  handleClose: () => void
}

/** Preview drawer props. */
export interface PerceptualPreviewDrawerProps {
  onClose?: () => void
}

/** Perceptual file preview drawer (560px right-side drawer). */
const PerceptualPreviewDrawer = forwardRef<PerceptualPreviewDrawerRef, PerceptualPreviewDrawerProps>(({ onClose }, ref) => {
  const { t } = useTranslation()
  const [visible, setVisible] = useState(false)
  const [record, setRecord] = useState<PerceptualTimelineRecord | null>(null)

  const handleOpen = (nextRecord: PerceptualTimelineRecord) => {
    setRecord(nextRecord)
    setVisible(true)
  }

  const handleClose = () => {
    setVisible(false)
    onClose?.()
  }

  useImperativeHandle(ref, () => ({ handleOpen, handleClose }))

  const filePath = getSafeFilePath(record?.file_path)

  return (
    <RbDrawer
      open={visible}
      onClose={handleClose}
      width={560}
      destroyOnHidden
      title={(
        <div
          className="rb:truncate rb:pr-2 rb:font-[MiSans-Bold] rb:font-bold rb:text-[16px] rb:text-gray-800"
          title={record?.file_name}
        >
          {record?.file_name || t('perceptualDetail.filePreview')}
        </div>
      )}
      extra={(
        <Flex align="center" gap={8}>
          {filePath && (
            <Button size="small" onClick={() => openFileInNewTab(filePath)}>
              {t('perceptualDetail.downloadFile')}
            </Button>
          )}
          <Button
            type="text"
            icon={<CloseOutlined />}
            aria-label={t('perceptualDetail.closePreview')}
            onClick={handleClose}
          />
        </Flex>
      )}
    >
      {record && <PerceptualPreviewContent record={record} />}
    </RbDrawer>
  )
})

PerceptualPreviewDrawer.displayName = 'PerceptualPreviewDrawer'

export default PerceptualPreviewDrawer
