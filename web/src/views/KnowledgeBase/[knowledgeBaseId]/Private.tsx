import QaWorkspace from '../components/QA/QaWorkspace';
import { isQaLibrary } from '../qaTypes';
import { type FC } from 'react';
import { Flex, Spin } from 'antd';
import { useTranslation } from 'react-i18next';

import Empty from '@/components/Empty';
import { usePrivateKnowledgeBaseActions } from '../components/Private/hooks/usePrivateKnowledgeBaseActions';
import MetadataDrawer from '../components/MetadataDrawer';
import RecallTestDrawer from '../components/RecallTestDrawer';
import ShareModal from '../components/ShareModal';
import CreateKnowledgeBaseModal from '../components/CreateKnowledgeBaseModal';
import NoData from '@/assets/images/knowledgeBase/noData.png';
import FolderTree from '../components/Private/PrivateFiles/FolderTree';
import PrivateKnowledgeBaseWorkspace from '../components/Private/PrivateKnowledgeBaseWorkspace';
import PrivateFileWorkspace from '../components/Private/PrivateFiles/PrivateFileWorkspace';
import { usePrivateKnowledgeBasePage } from '../components/Private/hooks/usePrivateKnowledgeBasePage';
import { usePermission } from '@/hooks/usePermission';
import './Private.css';

const Private: FC = () => {
  const { t } = useTranslation();
  const { hasAction } = usePermission();
  const {
    autoExpandPath,
    fileWorkspaceRef,
    folder,
    folderPath,
    folderTreeRefreshKey,
    knowledgeBase,
    knowledgeBaseFolderPath,
    knowledgeBaseId,
    loading,
    parentId,
    query,
    selectedKeys,
    fetchKnowledgeBaseDetail,
    handleFolderPathChange,
    handleFolderSelect,
    refreshDirectoryTree,
    refreshFolderTree,
    setQuery,
    directoryCollapsed,
    onToggleDirectory,
  } = usePrivateKnowledgeBasePage();
  const actions = usePrivateKnowledgeBaseActions(knowledgeBase, fetchKnowledgeBaseDetail);


  if (loading) {
    return (
      <Flex align="center" justify="center" className="rb:h-full!">
        <Spin size="large" />
      </Flex>
    );
  }

  if (!knowledgeBase) {
    return (
      <Empty
        url={NoData}
        subTitle={t('knowledgeBase.knowledgeBaseNotFound')}
        size={[260, 180]}
        className="rb:h-full!"
      />
    );
  }

  if (isQaLibrary(knowledgeBase.type)) {
    return <QaWorkspace key={knowledgeBase.id} initial={knowledgeBase} />;
  }

  return (
    <>
      <PrivateKnowledgeBaseWorkspace
        knowledgeBase={knowledgeBase}
        knowledgeBaseId={knowledgeBaseId}
        breadcrumbPath={{
          knowledgeBaseFolderPath,
          knowledgeBase: { id: knowledgeBase.id, name: knowledgeBase.name, type: 'knowledgeBase' },
          documentFolderPath: folderPath,
        }}
        directoryCollapsed={directoryCollapsed}
        onToggleDirectory={onToggleDirectory}
        onCopyKnowledgeBaseId={actions.copyKnowledgeBaseId}
        onKnowledgeBaseStatusChange={actions.changeKnowledgeBaseStatus}
        onShareKnowledgeBase={actions.shareKnowledgeBase}
        onOpenRecallTest={actions.openRecallTest}
        onOpenMetadata={actions.openMetadata}
        onOpenKnowledgeBaseSettings={actions.openKnowledgeBaseSettings}
        onBatchDownloadKnowledgeBase={actions.batchDownloadKnowledgeBase}
        onExportKnowledgeBaseQa={actions.exportKnowledgeBaseQa}
        onRefreshFiles={() => {
          fileWorkspaceRef.current?.refreshTable();
          refreshFolderTree();
        }}
        fileDirectory={(
          <FolderTree
            embedded
            multiple
            className="customTree"
            style={{ background: 'transparent' }}
            onSelect={handleFolderSelect}
            knowledgeBaseId={knowledgeBaseId}
            refreshKey={folderTreeRefreshKey}
            onCreateFolder={hasAction('business.knowledge:create') ? (targetParentId, parentName, parentPath) => fileWorkspaceRef.current?.openCreateFolder(targetParentId, parentName, parentPath) : undefined}
            onFolderPathChange={handleFolderPathChange}
            selectedKeys={selectedKeys}
            autoExpandPath={autoExpandPath}
            rootTitle={t('knowledgeBase.allFiles')}
            rootSelected={selectedKeys.length === 0}
            onRootSelect={() => {
              handleFolderSelect([]);
              handleFolderPathChange([]);
            }}
          />
        )}
        fileContent={(openWikiPage) => (
          <PrivateFileWorkspace
            key={knowledgeBaseId}
            ref={fileWorkspaceRef}
            knowledgeBase={knowledgeBase}
            knowledgeBaseId={knowledgeBaseId}
            parentId={parentId}
            folder={folder}
            folderPath={folderPath}
            knowledgeBaseFolderPath={knowledgeBaseFolderPath}
            query={query}
            setQuery={setQuery}
            directoryCollapsed={directoryCollapsed}
            onToggleDirectory={onToggleDirectory}
            onRefreshKnowledgeBase={(silent) => fetchKnowledgeBaseDetail(undefined, silent)}
            onRefreshDirectory={refreshDirectoryTree}
            onOpenWikiPage={openWikiPage}
          />
        )}
      />
      <MetadataDrawer ref={actions.metadataDrawerRef} />
      <RecallTestDrawer ref={actions.recallTestDrawerRef} />
      <ShareModal ref={actions.shareModalRef} />
      <CreateKnowledgeBaseModal
        ref={actions.createKbModalRef}
        refreshTable={() => {
          void fetchKnowledgeBaseDetail();
        }}
      />
    </>
  );
};

export default Private;
