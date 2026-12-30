/**
 * Knowledge base management page (replicates the prototype #/knowledge-base)
 * Uses the v1 API: list / directory tree / view detail / create knowledge base or directory / partial update;
 * delete and copy reuse the existing API (the v1 docs do not provide the corresponding capabilities).
 * The card list uses PageScrollList for infinite scroll pagination.
 */
import { useCallback, useEffect, useMemo, useRef, useState, type FC } from 'react';
import { App, Button, Flex } from 'antd';
import { PlayCircleOutlined, StopOutlined } from '@ant-design/icons';
import type { MenuProps } from 'antd';
import { useLocation, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import { deleteKnowledgeBase } from '@/api/knowledgeBase';
import {
  getKnowledgeBaseDetailV1,
  getKnowledgeBaseFolderTreeV1,
  getKnowledgeBaseListV1Url,
  patchKnowledgeBaseV1,
} from '@/api/knowledgeBaseV1';
import SearchInput from '@/components/SearchInput';
import PageScrollList, { type PageScrollListRef } from '@/components/PageScrollList';
import { useBreadcrumbManager, type BreadcrumbItem } from '@/hooks/useBreadcrumbManager';
import type {
  V1FolderTreeNode,
  V1KnowledgeListItem,
  V1ListQuery,
} from '@/views/KnowledgeBase/typesV1';
import { menuItems } from './constants';
import CreateFolderV1Modal, { type CreateFolderV1ModalRef } from './components/CreateFolderV1Modal';
import { isQaLibrary } from './qaTypes';
import CreateKnowledgeBaseModal, { type CreateKnowledgeBaseModalRef } from './components/CreateKnowledgeBaseModal';
import CopyModal, { type CopyModalRef } from './components/CopyModal';
import DirectorySidebar from './components/DirectorySidebar';
import KbV1Card from './components/KbV1Card';
import { usePermission } from '@/hooks/usePermission';

const KnowledgeBaseManagement: FC = () => {
  const { t } = useTranslation();
  const { hasAction } = usePermission();
  const navigate = useNavigate();
  const location = useLocation();
  const { modal, message: messageApi } = App.useApp();

  const [tree, setTree] = useState<V1FolderTreeNode[]>([]);
  const [selectedFolder, setSelectedFolder] = useState<V1FolderTreeNode | null>(null);
  const [selectedFolderPath, setSelectedFolderPath] = useState<V1FolderTreeNode[]>([]);
  const [autoExpandPath, setAutoExpandPath] = useState<string[]>([]);
  const [sharedMode, setSharedMode] = useState(false);
  const [keyword, setKeyword] = useState<string | undefined>();
  const [total, setTotal] = useState(0);
  const [loadedItems, setLoadedItems] = useState<V1KnowledgeListItem[]>([]);

  const folderModalRef = useRef<CreateFolderV1ModalRef>(null);
  const kbModalRef = useRef<CreateKnowledgeBaseModalRef>(null);
  const copyModalRef = useRef<CopyModalRef>(null);
  const pageScrollListRef = useRef<PageScrollListRef>(null);
  // Folder id chain (root → parent) to auto-expand after creating a folder.
  const pendingExpandPathRef = useRef<string[]>([]);

  const fetchTree = useCallback(() => {
    getKnowledgeBaseFolderTreeV1()
      .then((res) => setTree(res.folders ?? []))
      .catch(() => setTree([]));
  }, []);

  useEffect(() => {
    fetchTree();
  }, [fetchTree]);

  const refresh = () => {
    pageScrollListRef.current?.refresh();
    fetchTree();
  };

  const listQuery: V1ListQuery = useMemo(() => ({
    parent_id: selectedFolder?.id,
    orderby: 'created_at',
    desc: true,
    keywords: keyword?.trim() || undefined,
    is_shared: sharedMode,
    exclude_types: 'Folder',
  }), [selectedFolder?.id, keyword, sharedMode]);

  const handleSearch = (value?: string) => {
    setKeyword(value?.trim() || undefined);
  };

  const handleSelectAll = useCallback(() => {
    setSelectedFolder(null);
    setSelectedFolderPath([]);
    setSharedMode(false);
  }, []);

  const handleSelectFolder = useCallback((folder: V1FolderTreeNode, path: V1FolderTreeNode[]) => {
    setSelectedFolder(folder);
    setSelectedFolderPath(path);
    setSharedMode(false);
  }, []);

  const handleSharedSpaces = () => {
    setSharedMode(true);
    setSelectedFolder(null);
    setSelectedFolderPath([]);
  };

  const handleBreadcrumbFolderClick = useCallback((folderId: string) => {
    const index = selectedFolderPath.findIndex((folder) => folder.id === folderId);
    if (index < 0) return;
    setSelectedFolder(selectedFolderPath[index]);
    setSelectedFolderPath(selectedFolderPath.slice(0, index + 1));
    setSharedMode(false);
  }, [selectedFolderPath]);

  // Consume breadcrumb navigation state pushed from detail pages (non /knowledge-base pages):
  // auto-expand the directory tree to the target folder and select it.
  useEffect(() => {
    const state = location.state as {
      navigateToFolder?: string;
      folderPath?: BreadcrumbItem[];
      resetToRoot?: boolean;
      createQa?: boolean;
    } | null;

    if (!state || Object.keys(state).length === 0) return;

    if (state.createQa && hasAction('business.knowledge:create')) {
      kbModalRef.current?.handleOpen(null, 'qa');
    } else if (state.resetToRoot) {
      handleSelectAll();
      setAutoExpandPath([]);
    } else if (state.navigateToFolder && state.folderPath?.length) {
      // Populate the breadcrumb / list immediately from folderPath; the sidebar will
      // overwrite these with real nodes once it finishes expanding.
      const path = state.folderPath.map((item): V1FolderTreeNode => ({
        id: item.id,
        name: item.name,
        parent_id: null,
        knowledge_count: 0,
        has_children: false,
      }));
      setSelectedFolderPath(path);
      setSelectedFolder(path[path.length - 1] ?? null);
      setSharedMode(false);
      setAutoExpandPath(state.folderPath.map((item) => item.id));
    }

    // Clear the consumed state to avoid re-triggering on re-render.
    navigate(location.pathname, { replace: true, state: {} });
  }, [location.state, location.pathname, navigate, handleSelectAll, hasAction]);

  const { updateBreadcrumbs } = useBreadcrumbManager({
    breadcrumbType: 'list',
    onKnowledgeBaseMenuClick: handleSelectAll,
    onKnowledgeBaseFolderClick: handleBreadcrumbFolderClick,
  });

  useEffect(() => {
    updateBreadcrumbs({
      knowledgeBaseFolderPath: selectedFolderPath.map((folder) => ({
        id: folder.id,
        name: folder.name,
        type: 'folder' as const,
      })),
      documentFolderPath: [],
    });
  }, [selectedFolderPath, updateBreadcrumbs]);

  const handleAddFolder = (folder: V1FolderTreeNode) => {
    // The "+" button only appears on level 0/1 nodes, whose full path can be derived from parent_id.
    pendingExpandPathRef.current = folder.parent_id
      ? [folder.parent_id, folder.id]
      : [folder.id];
    folderModalRef.current?.handleOpen(folder.id);
  };

  const handleNewFolder = () => {
    pendingExpandPathRef.current = selectedFolder
      ? selectedFolderPath.map((folder) => folder.id)
      : [];
    folderModalRef.current?.handleOpen(selectedFolder?.id);
  };

  const handleFolderCreated = useCallback(() => {
    setAutoExpandPath(pendingExpandPathRef.current);
    pendingExpandPathRef.current = [];
  }, []);

  const handleEditFolder = (folder: V1FolderTreeNode) => {
    getKnowledgeBaseDetailV1(folder.id).then((detail) => {
      folderModalRef.current?.handleEdit(folder, detail.description);
    });
  };

  const handleDeleteFolder = (folder: V1FolderTreeNode) => {
    modal.confirm({
      title: t('common.deleteWarning'),
      content: t('common.deleteWarningContent', { content: folder.name }),
      onOk: () => deleteKnowledgeBase(folder.id).then((res) => {
        if (res) {
          messageApi.success(t('common.deleteSuccess'));
          if (selectedFolder?.id === folder.id) {
            setSelectedFolder(null);
            setSelectedFolderPath([]);
          }
          refresh();
        }
      }),
    });
  };

  const handleToDetail = (item: V1KnowledgeListItem) => {
    const shared = item.is_shared || item.permission_id === 'Share';
    const targetPath = shared
      ? `/knowledge-base/${item.id}/share`
      : `/knowledge-base/${item.id}/private`;
    navigate(targetPath, {
      state: {
        fromKnowledgeBaseList: true,
        knowledgeBaseFolderPath: item.folder_path,
        parentId: listQuery.parent_id,
        timestamp: Date.now(), // Add a timestamp to ensure the navigation state differs each time
      },
    });
  };

  const handleEdit = (item: V1KnowledgeListItem) => {
    getKnowledgeBaseDetailV1(item.id).then((detail) => {
      kbModalRef.current?.handleOpen(detail);
    });
  };

  const handleCopy = (item: V1KnowledgeListItem) => {
    copyModalRef.current?.handleOpen(item as never);
  };

  const handleDelete = (item: V1KnowledgeListItem) => {
    modal.confirm({
      title: t('common.deleteWarning'),
      content: t('common.deleteWarningContent', { content: item.name }),
      onOk: () => {
        deleteKnowledgeBase(item.id).then(() => {
          messageApi.success(t('common.deleteSuccess'));
          refresh();
        })
      },
    });
  };

  const getMenuItems = (item: V1KnowledgeListItem): MenuProps['items'] => {
    const permissionCodeOf: Record<string, string> = {
      edit: 'business.knowledge:save_config',
      copy: 'business.knowledge:copy',
      delete: 'business.knowledge:delete',
    };
    if (isQaLibrary(item.type) && item.is_shared) return [];
    const items: NonNullable<MenuProps['items']> = (item.is_shared ? menuItems.filter(menu => menu.key === 'delete') : menuItems)
      .filter((menu) => hasAction(permissionCodeOf[menu.key]))
      .map((menu) => ({
        ...menu,
        label: t(`knowledgeBase.${menu.key}`),
        icon: <div className={clsx('rb:size-4 rb:bg-cover', menu.icon)} />,
        onClick: () => {
          if (menu.key === 'edit') handleEdit(item);
          if (menu.key === 'copy') handleCopy(item);
          if (menu.key === 'delete') handleDelete(item);
        },
      }));
    if (isQaLibrary(item.type) && hasAction(permissionCodeOf.edit)) {
      const enabled = item.status === 1;
      const deleteIndex = items.findIndex(action => action?.key === 'delete');
      items.splice(deleteIndex < 0 ? items.length : deleteIndex, 0, {
        key: 'toggle',
        label: t(enabled ? 'knowledgeBase.qaLibrary.disable' : 'common.enable'),
        icon: enabled ? <StopOutlined /> : <PlayCircleOutlined />,
        onClick: () => {
          patchKnowledgeBaseV1(item.id, { status: enabled ? 0 : 1 })
            .then(() => {
              messageApi.success(t('common.saveSuccess'));
              refresh();
            })
            .catch(() => undefined);
        },
      });
    }
    return items;
  }

  const locationTitle = selectedFolder?.name ?? (sharedMode ? t('knowledgeBase.sharedToMeKnowledgeBases') : t('knowledgeBase.allKnowledgeBases'));
  const sharedCount = loadedItems.filter((item) => item.permission_id === 'Share').length;

  return (
    <Flex vertical gap={16} className="rb:h-full! rb:min-h-0! rb:overflow-hidden!">

      <Flex gap={16} className="rb:flex-1! rb:min-h-0!">
        <DirectorySidebar
          folders={tree}
          selectedFolderId={selectedFolder?.id}
          sharedMode={sharedMode}
          onSelectAll={handleSelectAll}
          onSelectFolder={handleSelectFolder}
          onNewFolder={handleNewFolder}
          onSharedSpaces={handleSharedSpaces}
          onAddFolder={handleAddFolder}
          onEditFolder={handleEditFolder}
          onDeleteFolder={handleDeleteFolder}
          autoExpandPath={autoExpandPath}
        />

        <Flex vertical gap={8} className="rb:flex-1! rb:min-w-0! rb:min-h-0! rb:overflow-hidden!">
          <Flex align="center" justify="space-between" className="rb:shrink-0!">
            <div>
              <h2 className="rb:m-0! rb:text-lg rb:font-semibold">{locationTitle}</h2>
              <p className="rb:mt-1! rb:text-[12px] rb:text-gray-500">
                {keyword
                  ? t('knowledgeBase.foundKnowledgeBases', { count: sharedMode ? sharedCount : total })
                  : sharedMode
                  ? t('knowledgeBase.sharedFromOtherSpaces', { count: sharedCount })
                  : selectedFolder
                  ? t('knowledgeBase.folderKnowledgeBaseCount', { count: total })
                  : t('knowledgeBase.spaceKnowledgeBaseCount', { count: total })
                }
              </p>
            </div>
            <Flex align="center" gap={8}>
              <SearchInput placeholder={t('knowledgeBase.searchKnowledgeBases')} onSearch={handleSearch} className="rb:w-72!" />
              {!sharedMode && hasAction('business.knowledge:create') &&
                <Button type="primary" onClick={() => kbModalRef.current?.handleOpen(null, 'basic', selectedFolder?.id)}>
                  + {t('knowledgeBase.createModal.createTitle')}
                </Button>
              }
            </Flex>
          </Flex>

          <PageScrollList<V1KnowledgeListItem, V1ListQuery>
            ref={pageScrollListRef}
            url={getKnowledgeBaseListV1Url}
            query={listQuery}
            column={3}
            heightClass="rb:flex-1!"
            className="rb:flex-1!"
            onTotalChange={setTotal}
            onLoad={(res) => {
              const page = res?.page?.page ?? 1;
              const items: V1KnowledgeListItem[] = Array.isArray(res?.items) ? res.items : [];
              setLoadedItems((prev) => (page === 1 ? items : [...prev, ...items]));
            }}
            renderItem={(item) => {
              return (
                <KbV1Card key={item.id} item={item} onOpen={handleToDetail} menuItems={getMenuItems(item)} />
              )
            }}
          />
        </Flex>
      </Flex>

      <CreateFolderV1Modal ref={folderModalRef} refresh={refresh} onCreated={handleFolderCreated} />
      <CreateKnowledgeBaseModal ref={kbModalRef} refreshTable={refresh} />
      <CopyModal ref={copyModalRef} refresh={refresh} />
    </Flex>
  );
};

export default KnowledgeBaseManagement;
