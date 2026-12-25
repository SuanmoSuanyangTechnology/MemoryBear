import { useEffect, useState } from 'react';
import { Divider, Dropdown, Flex, Spin, Tag, Tooltip, type MenuProps } from 'antd';
import { PlayCircleOutlined, StopOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import type { V1KnowledgeListItem } from '@/views/KnowledgeBase/typesV1';
import { usePermission } from '@/hooks/usePermission';
import { formatDateTime } from '@/utils/format';
import { isQaLibrary } from '../qaTypes';

interface KnowledgeBaseDetailHeaderProps {
  knowledgeBase: V1KnowledgeListItem;
  enabled: boolean;
  onCopyKnowledgeBaseId: () => void;
  onOpenKnowledgeBaseSettings: () => void;
  onShareKnowledgeBase: () => void;
  onOpenRecallTest: () => void;
  onOpenMetadata?: () => void;
  onBatchDownloadKnowledgeBase?: () => void;
  /** Document libraries only: Q&A libraries export from their own toolbar. */
  onExportKnowledgeBaseQa?: () => void;
  onToggleStatus: (enabled: boolean) => void | Promise<void>;
  operationsLoading?: boolean;
  readOnly?: boolean;
}

const iconClass = {
  settings: "rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/knowledgeBase/setting.svg')]",
  share: "rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/knowledgeBase/share.svg')]",
  recallTest: "rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/knowledgeBase/recallTest.svg')]",
  metadata: "rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/knowledgeBase/metadata.svg')]",
  export: "rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/knowledgeBase/export.svg')]",
};

/** Shared delivery header for document and Q&A knowledge base detail pages. */
export default function KnowledgeBaseDetailHeader({
  knowledgeBase,
  enabled,
  onCopyKnowledgeBaseId,
  onOpenKnowledgeBaseSettings,
  onShareKnowledgeBase,
  onOpenRecallTest,
  onOpenMetadata,
  onBatchDownloadKnowledgeBase,
  onExportKnowledgeBaseQa,
  onToggleStatus,
  operationsLoading,
  readOnly = false,
}: KnowledgeBaseDetailHeaderProps) {
  const { t } = useTranslation();
  const { hasAction } = usePermission();
  const qa = isQaLibrary(knowledgeBase.type);
  const canEdit = !readOnly && hasAction('business.knowledge:save_config');
  const [statusEnabled, setStatusEnabled] = useState(enabled);

  useEffect(() => {
    setStatusEnabled(enabled);
  }, [enabled]);

  const handleToggleStatus = () => {
    const next = !statusEnabled;
    setStatusEnabled(next);
    void Promise.resolve(onToggleStatus(next)).catch(() => setStatusEnabled(!next));
  };

  const rawItems: NonNullable<MenuProps['items']> = [
    ...(canEdit ? [{
      key: 'settings',
      icon: <div className={iconClass.settings} />,
      label: t('knowledgeBase.qaLibrary.settings'),
      onClick: onOpenKnowledgeBaseSettings,
    }] : []),
    ...(!readOnly && hasAction('business.knowledge:share') ? [{
      key: 'share',
      icon: <div className={iconClass.share} />,
      label: t('knowledgeBase.share'),
      onClick: onShareKnowledgeBase,
    }] : []),
    ...(hasAction('business.knowledge:test') ? [{
      key: 'recallTest',
      icon: <div className={iconClass.recallTest} />,
      label: t('knowledgeBase.recallTest'),
      disabled: qa && !statusEnabled,
      onClick: onOpenRecallTest,
    }] : []),
    ...(!qa && hasAction('business.knowledge:configure') && onOpenMetadata ? [{
      key: 'metadata',
      icon: <div className={iconClass.metadata} />,
      label: t('knowledgeBase.metadata.label'),
      onClick: onOpenMetadata,
    }] : []),
    { type: 'divider' as const },
    ...(!qa && hasAction('business.knowledge:export') ? [
      ...(onBatchDownloadKnowledgeBase ? [{
        key: 'batchDownload',
        icon: <div className={iconClass.export} />,
        label: t('knowledgeBase.batchDownload'),
        onClick: onBatchDownloadKnowledgeBase,
      }] : []),
      ...(onExportKnowledgeBaseQa ? [{
        key: 'exportQa',
        icon: <div className={iconClass.export} />,
        label: t('knowledgeBase.exportQa'),
        onClick: onExportKnowledgeBaseQa,
      }] : []),
    ] : []),
    { type: 'divider' as const },
    ...((qa ? canEdit : !readOnly) ? [{
      key: 'toggleStatus',
      icon: statusEnabled
        ? <StopOutlined className="rb:text-[16px]" />
        : <PlayCircleOutlined className="rb:text-[16px]" />,
      label: t(statusEnabled ? 'knowledgeBase.disableKnowledgeBase' : 'knowledgeBase.enableKnowledgeBase'),
      onClick: handleToggleStatus,
    }] : []),
  ];
  const operationItems = rawItems.filter((item, index, array) => {
    if (!item || (item as { type?: string }).type !== 'divider') return true;
    const prev = array[index - 1];
    const next = array[index + 1];
    const isLeading = !prev;
    const isTrailing = !next;
    const isConsecutive = !!(prev && (prev as { type?: string }).type === 'divider');
    return !isLeading && !isTrailing && !isConsecutive;
  });

  return (
    <Flex align="center" justify="space-between" gap={12} className="rb:pl-3! rb:pt-3! rb:pr-6! rb:overflow-hidden!">
      <Flex vertical gap={4} className="rb:flex-1! rb:overflow-hidden!">
        <Flex align="center" gap={8}>
          <Tooltip title={knowledgeBase.name} placement="topLeft">
            <span className="rb:truncate rb:min-w-0 rb:inline-flex-1! rb:text-[16px] rb:font-medium rb:text-[#171719]">{knowledgeBase.name}</span>
          </Tooltip>
          <Tag color={statusEnabled ? 'success' : 'default'} className="rb:shrink-0!">
            {t(statusEnabled ? 'common.enable' : 'common.disable')}
          </Tag>
          {readOnly && <Tag className="rb:shrink-0!">{t('knowledgeBase.qaLibrary.readOnly')}</Tag>}
        </Flex>
        <Flex align="center" className="rb:text-gray-600 rb:text-[12px]">
          <Flex gap={4} align="center" className="rb:cursor-pointer rb:hover:text-gray-900 rb:group" onClick={onCopyKnowledgeBaseId}>
            ID: {knowledgeBase.id}
            <div className="rb:size-3.5 rb:bg-cover rb:bg-[url('@/assets/images/common/copy.svg')] rb:shrink-0 rb:group-hover:bg-[url('@/assets/images/common/copy_dark.svg')]" />
          </Flex>
          <Divider type="vertical" className="rb:mx-4!" />
          <span>{t('knowledgeBase.created')}{t('knowledgeBase.time')}: {formatDateTime(knowledgeBase.created_at) || '-'}</span>
          <Divider type="vertical" className="rb:mx-4!" />
          <span>{t('knowledgeBase.updated')}{t('knowledgeBase.time')}: {formatDateTime(knowledgeBase.updated_at) || '-'}</span>
        </Flex>
      </Flex>

      {operationItems.length > 0 && (
        <div className="rb:shrink-0">
          <Dropdown menu={{ items: operationItems }} placement="bottomRight" trigger={['click']} disabled={operationsLoading}>
            <button
              type="button"
              aria-label={t('knowledgeBase.knowledgeBaseOperations')}
              title={t('knowledgeBase.knowledgeBaseOperations')}
              disabled={operationsLoading}
              className={`rb:group rb:inline-flex rb:size-8 rb:items-center rb:justify-center rb:rounded-lg rb:border-0 rb:bg-transparent rb:p-0! ${operationsLoading ? 'rb:cursor-not-allowed rb:opacity-60' : 'rb:cursor-pointer rb:hover:bg-[#F0F3F8]'}`}
            >
              {operationsLoading
                ? <Spin size="small" />
                : (
                  <span className="rb:size-5 rb:bg-cover rb:bg-[url('@/assets/images/common/more.svg')] rb:group-hover:bg-[url('@/assets/images/common/more_hover.svg')]" />
                )}
            </button>
          </Dropdown>
        </div>
      )}
    </Flex>
  );
}
