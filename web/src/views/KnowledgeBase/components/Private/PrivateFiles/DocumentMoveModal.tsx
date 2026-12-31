import { useEffect, useState } from 'react';
import { Button, Flex } from 'antd';
import { useTranslation } from 'react-i18next';

import RbModal from '@/components/RbModal';
import FolderTree from './FolderTree';

interface DocumentMoveModalProps {
  open: boolean;
  knowledgeBaseId: string;
  /** Number of documents being moved. */
  count: number;
  /** Single-document mode: the name of the document being moved. */
  documentName?: string;
  /** Current folder path shown in the single-document description. */
  currentPath?: string;
  loading?: boolean;
  onCancel: () => void;
  onConfirm: (parentId: string) => void;
}

/** Folder picker for moving one or more documents; selecting the root sends kb_id as parent_id. */
const DocumentMoveModal = ({
  open,
  knowledgeBaseId,
  count,
  documentName,
  currentPath,
  loading = false,
  onCancel,
  onConfirm,
}: DocumentMoveModalProps) => {
  const { t } = useTranslation();
  const [targetId, setTargetId] = useState(knowledgeBaseId);
  const single = count === 1 && Boolean(documentName);

  useEffect(() => {
    if (open) setTargetId(knowledgeBaseId);
  }, [knowledgeBaseId, open]);

  const selectedKeys = targetId === knowledgeBaseId ? [] : [targetId];

  return (
    <RbModal
      title={single
        ? t('knowledgeBase.batch.moveSingleTitle', { name: documentName })
        : t('knowledgeBase.batch.moveTitle', { count })}
      open={open}
      onCancel={onCancel}
      footer={(
        <Flex align="center" justify="flex-end" gap={8}>
          <Button onClick={onCancel} disabled={loading}>{t('common.cancel')}</Button>
          <Button type="primary" loading={loading} onClick={() => onConfirm(targetId)}>
            {t('knowledgeBase.batch.confirmMove')}
          </Button>
        </Flex>
      )}
    >
      <Flex vertical gap={12}>
        <p className="rb:m-0! rb:text-[13px] rb:text-gray-600">
          {single
            ? t('knowledgeBase.batch.moveSingleDesc', { path: currentPath || t('knowledgeBase.allFiles') })
            : t('knowledgeBase.batch.moveDesc', { path: currentPath || t('knowledgeBase.allFiles') })}
        </p>
        <div className="rb:max-h-80 rb:overflow-y-auto rb:rounded-lg rb:border rb:border-[#E8EBEF] rb:p-2!">
          <FolderTree
            embedded
            className="customTree"
            style={{ background: 'transparent' }}
            knowledgeBaseId={knowledgeBaseId}
            rootTitle={t('knowledgeBase.allFiles')}
            rootSelected={targetId === knowledgeBaseId}
            selectedKeys={selectedKeys}
            onRootSelect={() => setTargetId(knowledgeBaseId)}
            onSelect={(keys) => setTargetId(keys.length ? String(keys[0]) : knowledgeBaseId)}
          />
        </div>
      </Flex>
    </RbModal>
  );
};

export default DocumentMoveModal;
