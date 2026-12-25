import { useCallback, useRef, useState } from 'react';
import { Alert, App, Button, Drawer, Dropdown, Empty, Input, Pagination, Segmented, Spin, Tooltip, type MenuProps } from 'antd';
import {
  CopyOutlined, DownloadOutlined, ExperimentOutlined, MessageOutlined, MoreOutlined,
  PlayCircleOutlined, PlusOutlined, SearchOutlined, SettingOutlined, ShareAltOutlined, StopOutlined,
} from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { isAxiosError } from 'axios';
import copy from 'copy-to-clipboard';
import { usePermission } from '@/hooks/usePermission';
import { getKnowledgeBaseDetailV1, patchKnowledgeBaseV1 } from '@/api/knowledgeBaseV1';
import { deleteQaEntry, exportQaEntries, getQaEntry, setQaEnabled } from '@/api/qaEntries';
import type { QaEntry } from '../../qaTypes';
import type { V1KnowledgeListItem } from '../../typesV1';
import type { ShareModalRef } from '../../types';
import CreateKnowledgeBaseModal, { type CreateKnowledgeBaseModalRef } from '../CreateKnowledgeBaseModal';
import ShareModal from '../ShareModal';
import RecallTest from '../RecallTest';
import { useEntries, type Filter } from './useEntries';
import EntryEditor from './EntryEditor';
import EntryCard, { type EntryAction } from './EntryCard';
import ImportPanel from './ImportPanel';
import styles from './qa.module.css';

export default function QaWorkspace({ initial }: { initial: V1KnowledgeListItem }) {
  const { t } = useTranslation();
  const { modal, message } = App.useApp();
  const { hasAction } = usePermission();
  const [library, setLibrary] = useState(initial);
  const kb = library.id;
  const readOnly = library.is_shared || library.permission_id === 'Share';
  const canConfigure = !readOnly && hasAction('business.knowledge:save_config');
  const canImport = !readOnly && hasAction('business.knowledge:qa_import');
  const canExport = hasAction('business.knowledge:qa_export');
  const canCreate = !readOnly && hasAction('business.knowledge:qa_create');
  const canEdit = !readOnly && hasAction('business.knowledge:qa_update');
  const canToggle = !readOnly && hasAction('business.knowledge:qa_toggle');
  const canDelete = !readOnly && hasAction('business.knowledge:qa_delete');
  const enabled = library.status === 1 && library.source_status !== 0;
  const [editor, setEditor] = useState<{ entry?: QaEntry }>();
  const [pending, setPending] = useState<{ id: string; action: EntryAction }>();
  const [exporting, setExporting] = useState(false);
  const [testing, setTesting] = useState(false);
  const [reloadError, setReloadError] = useState(false);
  const [headerBusy, setHeaderBusy] = useState(false);
  const settings = useRef<CreateKnowledgeBaseModalRef>(null);
  const share = useRef<ShareModalRef>(null);
  const state = useEntries(kb);
  const { data, refresh } = state;

  const reload = useCallback(async () => {
    const latest = await getKnowledgeBaseDetailV1(kb);
    setLibrary(latest);
    setReloadError(false);
    return latest;
  }, [kb]);

  const exportItems = async (all: boolean) => {
    if (exporting) return;
    setExporting(true);
    try {
      await exportQaEntries(kb, library.name, all ? {} : state.criteria);
      message.success(t('knowledgeBase.exportQaSuccess'));
    } catch {
      message.error(t('knowledgeBase.qaLibrary.exportFailed'));
    } finally {
      setExporting(false);
    }
  };

  const runAction = async (entry: QaEntry, action: EntryAction) => {
    setPending({ id: entry.id, action });
    try {
      if (action === 'edit') {
        setEditor({ entry: await getQaEntry(kb, entry.id) });
        return;
      }
      if (action === 'toggle') await setQaEnabled(kb, entry);
      if (action === 'delete') await deleteQaEntry(kb, entry);
      message.success(t(action === 'delete' ? 'common.deleteSuccess' : 'common.saveSuccess'));
      refresh();
    } catch (error) {
      if (isAxiosError(error) && error.response?.status === 404) {
        message.warning(t('knowledgeBase.qaLibrary.changed'));
        refresh();
      }
    } finally {
      setPending(undefined);
    }
  };

  const act = (entry: QaEntry, action: EntryAction) => {
    if (pending) return;
    if (action !== 'delete') return void runAction(entry, action);
    modal.confirm({
      title: t('knowledgeBase.qaLibrary.remove'),
      content: t('knowledgeBase.qaLibrary.removeHint', { question: entry.standard_question }),
      okText: t('common.delete'),
      okButtonProps: { danger: true },
      onOk: () => runAction(entry, action),
    });
  };

  const openSettings = async () => {
    setHeaderBusy(true);
    try {
      settings.current?.handleOpen(await reload());
    } catch {
      setReloadError(true);
    } finally {
      setHeaderBusy(false);
    }
  };

  const menu: MenuProps['items'] = [];
  if (canConfigure) menu.push({ key: 'settings', icon: <SettingOutlined />, label: t('knowledgeBase.qaLibrary.settings'), onClick: openSettings });
  if (!readOnly && hasAction('business.knowledge:share')) {
    menu.push({ key: 'share', icon: <ShareAltOutlined />, label: t('knowledgeBase.share'), onClick: () => share.current?.handleOpen(kb, library) });
  }
  if (hasAction('business.knowledge:test')) {
    menu.push({ key: 'test', icon: <ExperimentOutlined />, label: t('knowledgeBase.recallTest'), disabled: !enabled, onClick: () => setTesting(true) });
  }
  if (canExport) menu.push({
    key: 'export', icon: <DownloadOutlined />, label: t('knowledgeBase.exportQa'),
    disabled: exporting || (!state.criteria.keyword && !data?.total_all), onClick: () => void exportItems(true),
  });
  if (canConfigure) {
    menu.push({ type: 'divider' }, {
      key: 'status', icon: enabled ? <StopOutlined /> : <PlayCircleOutlined />,
      label: t(enabled ? 'knowledgeBase.disableKnowledgeBase' : 'knowledgeBase.enableKnowledgeBase'),
      onClick: async () => {
        setHeaderBusy(true);
        try {
          setLibrary(await patchKnowledgeBaseV1(kb, { status: enabled ? 0 : 1 }));
        } catch {
          void reload().catch(() => setReloadError(true));
        } finally {
          setHeaderBusy(false);
        }
      },
    });
  }

  const filters = [
    { value: 'all', label: t('knowledgeBase.qaLibrary.all'), count: data?.total_all },
    { value: 'enabled', label: t('knowledgeBase.qaLibrary.enabled'), count: data?.total_enabled },
    { value: 'disabled', label: t('knowledgeBase.qaLibrary.disabled'), count: data?.total_disabled },
  ];
  const filtered = !!state.criteria.keyword || state.filter !== 'all';
  const add = () => setEditor({});
  const retry = <Button size="small" onClick={() => refresh()}>{t('knowledgeBase.qaLibrary.resume')}</Button>;

  return <section className={styles.workspace}>
    <header className={styles.header}>
      <div className={styles.identity}>
        <div className={styles.title}>
          <MessageOutlined className={styles.icon} />
          <h2 title={library.name}>{library.name}</h2>
          <span className={enabled ? styles.enabled : styles.disabled}>
            {t(enabled ? 'knowledgeBase.qaLibrary.enabled' : 'knowledgeBase.qaLibrary.disabled')}
          </span>
          {readOnly && <span className={styles.readOnly}>{t('knowledgeBase.qaLibrary.readOnly')}</span>}
        </div>
        <div className={styles.details}>
          <button type="button" title={kb} onClick={() => { if (copy(kb)) message.success(t('common.copySuccess')); }}>
            ID: {kb} <CopyOutlined />
          </button>
          <span title={library.description ?? ''}>{library.description}</span>
        </div>
      </div>
      {!!menu.length && <Dropdown menu={{ items: menu }} placement="bottomRight" trigger={['click']}>
        <Button loading={headerBusy} icon={<MoreOutlined rotate={90} />}>{t('knowledgeBase.qaLibrary.operations')}</Button>
      </Dropdown>}
    </header>
    {reloadError && <Alert showIcon type="warning" message={t('knowledgeBase.qaLibrary.pollError')}
      action={<Button onClick={() => void reload().catch(() => setReloadError(true))}>{t('knowledgeBase.qaLibrary.resume')}</Button>} />}
    <div className={styles.toolbar}>
      <Segmented value={state.filter} options={filters.map(f => ({
        value: f.value, label: `${f.label} (${f.count ?? '–'})`,
      }))} onChange={value => state.changeFilter(value as Filter)} />
      <Input allowClear prefix={<SearchOutlined />} placeholder={t('knowledgeBase.qaLibrary.search')}
        className={styles.search} value={state.input} onChange={e => state.setInput(e.target.value)} />
      <span className={styles.spacer} />
      {(canImport || canConfigure) && <ImportPanel kb={kb} canImport={canImport} canReplace={canDelete}
        rebuildId={library.qa_rebuild?.status === 'failed' ? undefined : library.qa_rebuild?.task_id}
        getCount={async () => (await reload()).qa_count ?? 0}
        onFinished={(changed, reembedding) => {
          if (reembedding) void reload().catch(() => setReloadError(true));
          else refresh(changed);
        }} />}
      {canExport && <Tooltip title={t('knowledgeBase.qaLibrary.exportFilter')}>
        <Button icon={<DownloadOutlined />} loading={exporting} disabled={!data?.page.total || state.loading || state.input.trim() !== (state.criteria.keyword ?? '')}
          onClick={() => void exportItems(false)}>{t('knowledgeBase.qaLibrary.export')}</Button>
      </Tooltip>}
      {canCreate && <Button type="primary" icon={<PlusOutlined />} onClick={add}>{t('knowledgeBase.qaLibrary.add')}</Button>}
    </div>
    <div className={styles.viewport} key={`${state.page}:${state.filter}:${state.criteria.keyword}`}>
      {state.failed ? <Alert type="error" showIcon action={retry} message={t('knowledgeBase.qaLibrary.loadFailed')} />
        : state.loading ? <div className={styles.center}><Spin /></div>
        : data?.items.length ? <div className={styles.cards}>
          {data.items.map(entry => <EntryCard key={entry.id} entry={entry}
            canEdit={canEdit} canToggle={canToggle} canDelete={canDelete} busy={!!pending} pendingAction={pending?.id === entry.id ? pending.action : undefined} act={act} />)}
        </div>
        : <div className={styles.center}>
          <Empty description={t(filtered ? 'knowledgeBase.qaLibrary.noMatch' : 'knowledgeBase.qaLibrary.empty')}>
            {filtered ? <Button onClick={() => refresh(true)}>{t('knowledgeBase.qaLibrary.clear')}</Button>
              : canCreate && <Button type="primary" onClick={add}>{t('knowledgeBase.qaLibrary.add')}</Button>}
          </Empty>
        </div>}
    </div>
    {data && data.page.total > data.page.pagesize && <Pagination align="end" size="small"
      className={styles.pages} current={state.page} total={data.page.total} pageSize={data.page.pagesize}
      showSizeChanger={false} onChange={state.setPage} />}
    {editor && (editor.entry ? canEdit : canCreate) && <EntryEditor kb={kb} entry={editor.entry} canToggle={canToggle} onClose={() => setEditor(undefined)}
      onSaved={created => { setEditor(undefined); refresh(created); }} />}
    <Drawer title={t('knowledgeBase.recallTest')} open={testing} onClose={() => setTesting(false)} width={1000} destroyOnHidden>
      <RecallTest qaLibrary={library} />
    </Drawer>
    {!readOnly && <>
      <ShareModal ref={share} />
      <CreateKnowledgeBaseModal ref={settings} refreshTable={() => void reload().catch(() => setReloadError(true))} />
    </>}
  </section>;
}
