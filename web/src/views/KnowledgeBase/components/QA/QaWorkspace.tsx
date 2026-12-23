import { useCallback, useEffect, useRef, useState } from 'react';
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
import { deleteQaEntry, exportQaEntries, getQaEntry, retryQaIndex, setQaEnabled } from '@/api/qaEntries';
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
  const canEdit = !readOnly && hasAction('business.knowledge:save_config');
  const canDelete = !readOnly && hasAction('business.knowledge:delete');
  const canExport = hasAction('business.knowledge:export');
  const canImport = !readOnly && hasAction('business.knowledge:upload');
  const enabled = library.status === 1 && library.source_status !== 0;
  const [editor, setEditor] = useState<{ entry?: QaEntry }>();
  const [busyId, setBusyId] = useState('');
  const [exporting, setExporting] = useState(false);
  const [testing, setTesting] = useState(false);
  const [rebuildError, setRebuildError] = useState(false);
  const [headerBusy, setHeaderBusy] = useState(false);
  const settings = useRef<CreateKnowledgeBaseModalRef>(null);
  const share = useRef<ShareModalRef>(null);
  const state = useEntries(kb);
  const { data, refresh } = state;

  const reload = useCallback(async () => {
    const latest = await getKnowledgeBaseDetailV1(kb);
    setLibrary(latest);
    setRebuildError(false);
    return latest;
  }, [kb]);

  useEffect(() => {
    if (!library.qa_rebuild || library.qa_rebuild.status === 'failed') return;
    let stopped = false;
    const timer = window.setTimeout(async () => {
      try {
        const current = await getKnowledgeBaseDetailV1(kb);
        if (stopped) return;
        setLibrary(current);
        if (!current.qa_rebuild) {
          refresh();
          message.success(t('knowledgeBase.qaLibrary.rebuilt'));
        }
      } catch {
        if (!stopped) setRebuildError(true);
      }
    }, 2000);
    return () => { stopped = true; clearTimeout(timer); };
  }, [library, kb, refresh, message, t]);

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
    setBusyId(entry.id);
    try {
      if (action === 'edit') {
        setEditor({ entry: await getQaEntry(kb, entry.id) });
        return;
      }
      if (action === 'retry') await retryQaIndex(kb, entry);
      if (action === 'toggle') await setQaEnabled(kb, entry);
      if (action === 'delete') await deleteQaEntry(kb, entry);
      message.success(t(action === 'delete' ? 'common.deleteSuccess' : 'common.saveSuccess'));
      refresh();
    } catch (error) {
      if (isAxiosError(error) && [404, 409].includes(error.response?.status ?? 0)) {
        message.warning(t('knowledgeBase.qaLibrary.changed'));
        refresh();
      }
    } finally {
      setBusyId('');
    }
  };

  const act = (entry: QaEntry, action: EntryAction) => {
    if (busyId) return;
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
      setRebuildError(true);
    } finally {
      setHeaderBusy(false);
    }
  };

  const menu: MenuProps['items'] = [];
  if (canEdit) menu.push({ key: 'settings', icon: <SettingOutlined />, label: t('knowledgeBase.qaLibrary.settings'), onClick: openSettings });
  if (!readOnly && hasAction('business.knowledge:share')) {
    menu.push({ key: 'share', icon: <ShareAltOutlined />, label: t('knowledgeBase.share'), onClick: () => share.current?.handleOpen(kb, library) });
  }
  if (hasAction('business.knowledge:test')) {
    menu.push({ key: 'test', icon: <ExperimentOutlined />, label: t('knowledgeBase.recallTest'), disabled: !enabled, onClick: () => setTesting(true) });
  }
  if (canExport) menu.push({
    key: 'export', icon: <DownloadOutlined />, label: t('knowledgeBase.exportQa'),
    disabled: exporting || !data?.total_all, onClick: () => void exportItems(true),
  });
  if (canEdit) {
    menu.push({ type: 'divider' }, {
      key: 'status', icon: enabled ? <StopOutlined /> : <PlayCircleOutlined />,
      label: t(enabled ? 'knowledgeBase.disableKnowledgeBase' : 'knowledgeBase.enableKnowledgeBase'),
      onClick: async () => {
        setHeaderBusy(true);
        try {
          setLibrary(await patchKnowledgeBaseV1(kb, { status: enabled ? 0 : 1 }));
        } catch {
          void reload().catch(() => setRebuildError(true));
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
    {rebuildError ? <Alert showIcon type="warning" message={t('knowledgeBase.qaLibrary.pollError')}
      action={<Button onClick={() => void reload().catch(() => setRebuildError(true))}>{t('knowledgeBase.qaLibrary.resume')}</Button>} />
      : library.qa_rebuild && <Alert showIcon type={library.qa_rebuild.status === 'failed' ? 'error' : 'info'}
        message={library.qa_rebuild.status === 'failed'
          ? t('knowledgeBase.qaLibrary.rebuildFailed', { reason: library.qa_rebuild.error_message })
          : t('knowledgeBase.qaLibrary.rebuilding')}
        action={canEdit && library.qa_rebuild.status === 'failed' && <Button size="small" onClick={openSettings}>{t('knowledgeBase.qaLibrary.settings')}</Button>} />}
    <div className={styles.toolbar}>
      <Segmented value={state.filter} options={filters.map(f => ({
        value: f.value, label: `${f.label} (${f.count ?? '–'})`,
      }))} onChange={value => state.changeFilter(value as Filter)} />
      <Input allowClear prefix={<SearchOutlined />} placeholder={t('knowledgeBase.qaLibrary.search')}
        className={styles.search} value={state.input} onChange={e => state.setInput(e.target.value)} />
      <span className={styles.spacer} />
      {canImport && <ImportPanel kb={kb} canReplace={canDelete} onFinished={() => refresh(true)} />}
      {canExport && <Tooltip title={t('knowledgeBase.qaLibrary.exportFilter')}>
        <Button icon={<DownloadOutlined />} loading={exporting} disabled={!data?.page.total || state.loading || state.input.trim() !== (state.criteria.keyword ?? '')}
          onClick={() => void exportItems(false)}>{t('knowledgeBase.qaLibrary.export')}</Button>
      </Tooltip>}
      {canEdit && <Button type="primary" icon={<PlusOutlined />} onClick={add}>{t('knowledgeBase.qaLibrary.add')}</Button>}
    </div>
    {state.paused && <Alert type="warning" showIcon action={retry} message={t('knowledgeBase.qaLibrary.pollError')} />}
    <div className={styles.viewport} key={`${state.page}:${state.filter}:${state.criteria.keyword}`}>
      {state.failed ? <Alert type="error" showIcon action={retry} message={t('knowledgeBase.qaLibrary.loadFailed')} />
        : state.loading ? <div className={styles.center}><Spin /></div>
        : data?.items.length ? <div className={styles.cards}>
          {data.items.map(entry => <EntryCard key={entry.id} entry={entry}
            canEdit={canEdit} canDelete={canDelete} busy={!!busyId} act={act} />)}
        </div>
        : <div className={styles.center}>
          <Empty description={t(data?.total_all ? 'knowledgeBase.qaLibrary.noMatch' : 'knowledgeBase.qaLibrary.empty')}>
            {data?.total_all ? <Button onClick={() => refresh(true)}>{t('knowledgeBase.qaLibrary.clear')}</Button>
              : canEdit && <Button type="primary" onClick={add}>{t('knowledgeBase.qaLibrary.add')}</Button>}
          </Empty>
        </div>}
    </div>
    {data && data.page.total > data.page.pagesize && <Pagination align="end" size="small"
      className={styles.pages} current={state.page} total={data.page.total} pageSize={data.page.pagesize}
      showSizeChanger={false} onChange={state.setPage} />}
    {editor && canEdit && <EntryEditor kb={kb} entry={editor.entry} onClose={() => setEditor(undefined)}
      onSaved={created => { setEditor(undefined); refresh(created); }} />}
    <Drawer title={t('knowledgeBase.recallTest')} open={testing} onClose={() => setTesting(false)} width={1000} destroyOnHidden>
      <RecallTest qaLibrary={library} />
    </Drawer>
    {!readOnly && <>
      <ShareModal ref={share} />
      <CreateKnowledgeBaseModal ref={settings} refreshTable={() => void reload().catch(() => setRebuildError(true))} />
    </>}
  </section>;
}
