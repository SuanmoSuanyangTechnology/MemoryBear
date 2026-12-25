import { useCallback, useRef, useState } from 'react';
import {
  Alert,
  App,
  Button,
  Empty,
  Flex,
  Pagination,
  Segmented,
  Spin,
  Tooltip,
} from 'antd';
import { DownloadOutlined, PlusOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { isAxiosError } from 'axios';
import copy from 'copy-to-clipboard';
import SearchInput from '@/components/SearchInput';
import { usePermission } from '@/hooks/usePermission';
import { getKnowledgeBaseDetailV1, patchKnowledgeBaseV1 } from '@/api/knowledgeBaseV1';
import { deleteQaEntry, exportQaEntries, getQaEntry, setQaEnabled } from '@/api/qaEntries';
import type { QaEntry } from '../../qaTypes';
import type { V1KnowledgeListItem } from '../../typesV1';
import type { RecallTestDrawerRef, ShareModalRef } from '../../types';
import CreateKnowledgeBaseModal, {
  type CreateKnowledgeBaseModalRef,
} from '../CreateKnowledgeBaseModal';
import KnowledgeBaseDetailHeader from '../KnowledgeBaseDetailHeader';
import ShareModal from '../ShareModal';
import RecallTestDrawer from '../RecallTestDrawer';
import { useEntries, type Filter } from './useEntries';
import EntryEditor from './EntryEditor';
import EntryCard, { type EntryAction } from './EntryCard';
import ImportPanel from './ImportPanel';

interface QaWorkspaceProps {
  initial: V1KnowledgeListItem;
}

/** Q&A library workspace: library header, entry list/filter/actions and import/export entry points. */
export default function QaWorkspace({ initial }: QaWorkspaceProps) {
  const { t } = useTranslation();
  const { modal, message } = App.useApp();
  const { hasAction } = usePermission();
  const [library, setLibrary] = useState(initial);
  const kb = library.id;
  const readOnly = library.is_shared || library.permission_id === 'Share';
  const canEdit = !readOnly && hasAction('business.knowledge:save_config');
  const canDelete = !readOnly && hasAction('business.knowledge:delete');
  const canExport = hasAction('business.knowledge:export');
  const canImport = !readOnly && hasAction('business.knowledge:upload');
  const enabled = library.status === 1 && library.source_status !== 0;
  const [editor, setEditor] = useState<{ entry?: QaEntry }>();
  const [pending, setPending] = useState<{ id: string; action: EntryAction }>();
  const [exporting, setExporting] = useState(false);
  const [reloadError, setReloadError] = useState(false);
  const [headerBusy, setHeaderBusy] = useState(false);
  const settings = useRef<CreateKnowledgeBaseModalRef>(null);
  const share = useRef<ShareModalRef>(null);
  const recallTest = useRef<RecallTestDrawerRef>(null);
  const state = useEntries(kb);
  const { data, refresh } = state;

  const reload = useCallback(() => getKnowledgeBaseDetailV1(kb).then(latest => {
    setLibrary(latest);
    setReloadError(false);
    return latest;
  }), [kb]);

  const exportItems = (all: boolean) => {
    if (exporting) return;
    setExporting(true);
    exportQaEntries(kb, library.name, all ? {} : state.criteria)
      .then(() => message.success(t('knowledgeBase.exportQaSuccess')))
      .catch(() => undefined)
      .finally(() => setExporting(false));
  };

  const runAction = (entry: QaEntry, action: EntryAction) => {
    setPending({ id: entry.id, action });
    const request = action === 'edit'
      ? getQaEntry(kb, entry.id).then(detail => {
        setEditor({ entry: detail });
      })
      : (action === 'toggle' ? setQaEnabled(kb, entry) : deleteQaEntry(kb, entry)).then(() => {
        message.success(t(action === 'delete' ? 'common.deleteSuccess' : 'common.saveSuccess'));
        refresh();
      });
    request
      .catch(error => {
        if (isAxiosError(error) && error.response?.status === 404) refresh();
      })
      .finally(() => setPending(undefined));
  };

  const act = (entry: QaEntry, action: EntryAction) => {
    if (pending) return;
    if (action !== 'delete') return runAction(entry, action);
    modal.confirm({
      title: t('knowledgeBase.qaLibrary.remove'),
      content: t('knowledgeBase.qaLibrary.removeHint', { question: entry.standard_question }),
      okText: t('common.delete'),
      okButtonProps: { danger: true },
      onOk: () => runAction(entry, action),
    });
  };

  const openSettings = () => {
    setHeaderBusy(true);
    reload()
      .then(latest => settings.current?.handleOpen(latest))
      .catch(() => setReloadError(true))
      .finally(() => setHeaderBusy(false));
  };

  const toggleStatus = (nextEnabled: boolean) => {
    setHeaderBusy(true);
    return patchKnowledgeBaseV1(kb, { status: nextEnabled ? 1 : 0 })
      .then(latest => {
        setLibrary(latest);
      })
      .catch(error => {
        void reload().catch(() => setReloadError(true));
        throw error;
      })
      .finally(() => setHeaderBusy(false));
  };

  const filters = [
    { value: 'all', label: t('knowledgeBase.qaLibrary.all'), count: data?.total_all },
    { value: 'enabled', label: t('knowledgeBase.qaLibrary.enabled'), count: data?.total_enabled },
    {
      value: 'disabled',
      label: t('knowledgeBase.qaLibrary.disabled'),
      count: data?.total_disabled,
    },
  ];
  const filtered = !!state.criteria.keyword || state.filter !== 'all';
  const add = () => setEditor({});
  const retry = (
    <Button size="small" onClick={() => refresh()}>
      {t('knowledgeBase.qaLibrary.resume')}
    </Button>
  );
  const retryReload = () => {
    void reload().catch(() => setReloadError(true));
  };
  const copyKnowledgeBaseId = () => {
    if (copy(kb)) message.success(t('common.copySuccess'));
  };

  return (
    <Flex
      component="section"
      vertical
      className="rb:h-full! rb:min-w-0 rb:min-h-0 rb:text-left rb:text-gray-900 rb:bg-white rb:border rb:border-gray-300 rb:rounded-[12px] rb:overflow-hidden rb:[container-type:inline-size]"
    >
      <KnowledgeBaseDetailHeader
        knowledgeBase={library}
        enabled={enabled}
        readOnly={readOnly}
        operationsLoading={headerBusy}
        onCopyKnowledgeBaseId={copyKnowledgeBaseId}
        onOpenKnowledgeBaseSettings={openSettings}
        onShareKnowledgeBase={() => share.current?.handleOpen(kb, library)}
        onOpenRecallTest={() => recallTest.current?.handleOpen(kb)}
        onToggleStatus={toggleStatus}
      />
      {reloadError && (
        <Alert
          showIcon
          type="warning"
          message={t('knowledgeBase.qaLibrary.pollError')}
          action={(
            <Button onClick={retryReload}>
              {t('knowledgeBase.qaLibrary.resume')}
            </Button>
          )}
        />
      )}
      <Flex
        wrap
        align="center"
        gap={10}
        className="rb:shrink-0! rb:px-5! rb:py-3.5! rb:bg-white rb:@max-[850px]:gap-2! rb:@max-[600px]:p-3!"
      >
        <Segmented
          value={state.filter}
          options={filters.map(f => ({
            value: f.value,
            label: `${f.label} (${f.count ?? '–'})`,
          }))}
          onChange={value => state.changeFilter(value as Filter)}
        />
        <SearchInput
          key={state.searchKey}
          variant="outlined"
          placeholder={t('knowledgeBase.qaLibrary.search')}
          onSearch={state.setInput}
          className="rb:w-[306px]! rb:min-w-0 rb:flex-[0_1_306px] rb:text-[13px] rb:@max-[1040px]:w-[190px]! rb:@max-[1040px]:flex-[1_1_190px] rb:@max-[600px]:w-full!"
        />
        <span className="rb:flex-1 rb:@max-[1040px]:hidden" />
        {(canImport || canEdit) && (
          <ImportPanel
            kb={kb}
            canImport={canImport}
            canReplace={canDelete}
            rebuildId={
              library.qa_rebuild?.status === 'failed' ? undefined : library.qa_rebuild?.task_id
            }
            getCount={() => reload().then(latest => latest.qa_count ?? 0)}
            onFinished={(changed, reembedding) => {
              if (reembedding) retryReload();
              else refresh(changed);
            }}
          />
        )}
        {canExport && (
          <Tooltip title={t('knowledgeBase.qaLibrary.exportFilter')}>
            <Button
              icon={<DownloadOutlined />}
              loading={exporting}
              disabled={
                !data?.page.total
                || state.loading
                || state.input.trim() !== (state.criteria.keyword ?? '')
              }
              onClick={() => exportItems(false)}
            >
              {t('knowledgeBase.qaLibrary.export')}
            </Button>
          </Tooltip>
        )}
        {canEdit && (
          <Button type="primary" icon={<PlusOutlined />} onClick={add}>
            {t('knowledgeBase.qaLibrary.add')}
          </Button>
        )}
      </Flex>
      <Flex
        vertical
        key={`${state.page}:${state.filter}:${state.criteria.keyword}`}
        className="rb:flex-1! rb:min-h-0 rb:overflow-y-auto rb:bg-slate-50 rb:px-5! rb:py-4! rb:border-t rb:border-gray-200 rb:@max-[600px]:p-3!"
      >
        {state.failed ? (
          <Alert
            type="error"
            showIcon
            action={retry}
            message={t('knowledgeBase.qaLibrary.loadFailed')}
          />
        ) : state.loading ? (
          <Flex align="center" justify="center" className="rb:min-h-full">
            <Spin />
          </Flex>
        ) : data?.items.length ? (
          <div className="rb:grid rb:gap-4 rb:grid-cols-2 rb:@max-[850px]:grid-cols-1">
            {data.items.map(entry => (
              <EntryCard
                key={entry.id}
                entry={entry}
                canEdit={canEdit}
                canDelete={canDelete}
                busy={!!pending}
                pendingAction={pending?.id === entry.id ? pending.action : undefined}
                act={act}
              />
            ))}
          </div>
        ) : (
          <Flex align="center" justify="center" className="rb:min-h-full">
            <Empty
              description={
                t(filtered ? 'knowledgeBase.qaLibrary.noMatch' : 'knowledgeBase.qaLibrary.empty')
              }
            >
              {filtered ? (
                <Button onClick={() => refresh(true)}>
                  {t('knowledgeBase.qaLibrary.clear')}
                </Button>
              ) : canEdit && (
                <Button type="primary" onClick={add}>
                  {t('knowledgeBase.qaLibrary.add')}
                </Button>
              )}
            </Empty>
          </Flex>
        )}
      </Flex>
      {data && data.page.total > (data.page.pagesize * state.page) && (
        <Pagination
          align="end"
          size="small"
          className="rb:shrink-0! rb:px-5! rb:py-3!"
          current={state.page}
          total={data.page.total}
          pageSize={data.page.pagesize}
          showSizeChanger={false}
          onChange={state.setPage}
        />
      )}
      {editor && canEdit && (
        <EntryEditor
          kb={kb}
          entry={editor.entry}
          onClose={() => setEditor(undefined)}
          onSaved={created => {
            setEditor(undefined);
            refresh(created);
          }}
        />
      )}
      <RecallTestDrawer ref={recallTest} qaLibrary={library} />
      {!readOnly && (
        <>
          <ShareModal ref={share} />
          <CreateKnowledgeBaseModal ref={settings} refreshTable={retryReload} />
        </>
      )}
    </Flex>
  );
}
