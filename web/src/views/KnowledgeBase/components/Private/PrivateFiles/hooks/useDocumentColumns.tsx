import { useMemo } from 'react';
import type { ReactNode } from 'react';
import { Flex } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import Tag from '@/components/Tag';
import { formatDateTime, formatFileSize } from '@/utils/format';
import { getFileIconClassByExtension } from '@/utils/fileIcon';
import type { V1DocumentsItem } from '@/views/KnowledgeBase/typesDocumentV1';
import { isQaDocument } from '@/views/KnowledgeBase/typesDocumentV1';
import DocumentStatusCell from '../DocumentStatusCell';

/** Remove the extension only when it sits at the end of the file name. */
const stripFileNameExtension = (fileName: string, fileExt?: string): string => {
  if (!fileExt) return fileName;
  const ext = fileExt.startsWith('.') ? fileExt : `.${fileExt}`;
  return fileName.toLowerCase().endsWith(ext.toLowerCase())
    ? fileName.slice(0, -ext.length)
    : fileName;
};

interface UseDocumentColumnsOptions {
  showActionColumn: boolean;
  onOpenDetail: (record: V1DocumentsItem) => void;
  onOpenTrace: (record: V1DocumentsItem) => void;
  renderActions: (record: V1DocumentsItem) => ReactNode;
}

const useDocumentColumns = ({
  showActionColumn,
  onOpenDetail,
  onOpenTrace,
  renderActions,
}: UseDocumentColumnsOptions): ColumnsType<V1DocumentsItem> => {
  const { t } = useTranslation();

  return useMemo(() => {
    const columns: ColumnsType<V1DocumentsItem> = [
      {
        title: t('knowledgeBase.name'),
        dataIndex: 'file_name',
        key: 'file_name',
        render: (text, record) => (
          <Flex align="center" gap={8} className="rb:min-w-0">
            <div
              className={clsx(
                'rb:size-5 rb:shrink-0 rb:bg-cover',
                getFileIconClassByExtension(record.file_ext, record.file_name),
              )}
            />
            <span
              title={record.file_name}
              className="rb:min-w-0 rb:max-w-[360px] rb:cursor-pointer rb:truncate rb:font-medium rb:text-gray-900 rb:hover:underline"
              onClick={() => onOpenDetail(record)}
            >
              {stripFileNameExtension(record.file_name || text, record.file_ext)}
            </span>
            {isQaDocument(record) && (
              <Tag color="warning" size="small">
                {t('knowledgeBase.legacyQa')}
              </Tag>
            )}
          </Flex>
        ),
      },
      {
        title: t('knowledgeBase.fileSize'),
        dataIndex: 'file_size',
        key: 'file_size',
        render: (fileSize) => formatFileSize(fileSize),
      },
      {
        title: t('knowledgeBase.uploadTime'),
        dataIndex: 'created_at',
        key: 'created_at',
        render: (value) => <span>{formatDateTime(value)}</span>,
      },
      {
        title: t('knowledgeBase.status'),
        key: 'status',
        width: 150,
        render: (_, record) => (
          <DocumentStatusCell record={record} t={t} onOpenTrace={onOpenTrace} />
        ),
      },
      { title: 'ID', dataIndex: 'id', key: 'id' },
      ...(showActionColumn ? [{
        title: t('common.operation'),
        key: 'action',
        fixed: 'right' as const,
        width: 100,
        render: (_: unknown, record: V1DocumentsItem) => renderActions(record),
      }] : []),
    ];
    return columns;
  }, [onOpenDetail, onOpenTrace, renderActions, showActionColumn, t]);
};

export default useDocumentColumns;
