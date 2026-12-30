/*
 * @Author: ZhaoYing 
 * @Date: 2026-02-03 16:27:52 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-12-18 18:39:03
 */
import { type FC, useRef, useMemo } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { Tabs, Dropdown, Flex } from 'antd';
import type { MenuProps } from 'antd';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import styles from '../index.module.css'
import type { Application, ApplicationModalRef, UploadWorkflowModalRef } from '@/views/ApplicationManagement/types';
import ApplicationModal from '@/views/ApplicationManagement/components/ApplicationModal'
import type { CopyModalRef, AgentRef, ClusterRef, WorkflowRef, FeaturesConfigForm } from '../types'
import { deleteApplication, appExport } from '@/api/application'
import CopyModal from './CopyModal'
import PageHeader from '@/components/Layout/PageHeader'
import UploadModal from '@/views/ApplicationManagement/components/UploadModal'
import SystemVariableModal, { type SystemVariableModalRef } from '@/views/Workflow/components/SystemVariableModal'
import { usePermission } from '@/hooks/usePermission'

/**
 * Tab keys for application configuration
 */
const tabKeys = ['arrangement', 'api', 'release', 'log', 'statistics']
const sharingTabKeys = [
  'test',
  'log',
  'api'
]

/** Tab key → tab permission code (the sharing test tab has no code and always shows) */
const tabPermissionCode: Record<string, string> = {
  arrangement: 'business.application:orchestration',
  api: 'business.application:api',
  release: 'business.application:publish',
  log: 'business.application:log_annotation',
  statistics: 'business.application:data_stats',
}

/**
 * Menu icon mapping
 */
const menuIcons: Record<string, string> = {
  edit: "rb:bg-[url('@/assets/images/common/edit_bold.svg')]",
  copy: "rb:bg-[url('@/assets/images/copy_hover.svg')]",
  export: "rb:bg-[url('@/assets/images/application/export.svg')]",
  uploadCover: "rb:bg-[url('@/assets/images/application/import.svg')]",
  delete: "rb:bg-[url('@/assets/images/common/delete_red_big.svg')]"
}

/**
 * Props for ConfigHeader component
 */
interface ConfigHeaderProps {
  /** Application data */
  application?: Application;
  /** Active tab key */
  activeTab: string;
  /** Tab change handler */
  handleChangeTab: (key: string) => void;
  /** Refresh application data */
  refresh: () => void;
  /** App component ref (Agent/Cluster/Workflow) */
  appRef?: React.RefObject<AgentRef | ClusterRef | WorkflowRef>
  /** Features config from parent state */
  features?: FeaturesConfigForm;
}

/**
 * Configuration header component
 * Displays application name, tabs, and action buttons
 */
const ConfigHeader: FC<ConfigHeaderProps> = ({
  application, activeTab, handleChangeTab, refresh,
  appRef,
}) => {
  const { t } = useTranslation();
  const { hasAction, hasTab } = usePermission();
  const navigate = useNavigate();
  const { id, source } = useParams();
  const applicationModalRef = useRef<ApplicationModalRef>(null);
  const copyModalRef = useRef<CopyModalRef>(null);
  const uploadModalRef = useRef<UploadWorkflowModalRef>(null);
  const systemVariableModalRef = useRef<SystemVariableModalRef>(null);

  /**
   * Format tab items for display
   */
  const formatTabItems = useMemo(() => {
    const isHideAnnotations = !application?.type || ['pure_workflow'].includes(application?.type as string) || source === 'sharing'

    const items = (source === 'sharing' ? sharingTabKeys : tabKeys)
      .filter((key) => !tabPermissionCode[key] || hasTab(tabPermissionCode[key]))
      .map(key => ({
        key,
        label: key === 'log' && !isHideAnnotations ? t('application.logAnnotations') : t(`application.${key}`),
      }))
    return items
  }, [source, application?.type, t, hasTab])
  /**
   * Handle menu item click
   */
  const handleClick: MenuProps['onClick'] = ({ key }) => {
    if (!application) return
    switch (key) {
      case 'edit':
        applicationModalRef.current?.handleOpen(application)
        break;
      case 'copy':
      case 'export': {
        const proceed = () => {
          if (key === 'copy') copyModalRef.current?.handleOpen()
          else appExport(application.id, application.name)
        }
        if (appRef?.current) appRef.current.handleSave(false).then(proceed, () => {})
        else proceed()
        break
      }
      case 'delete':
        handleDelete()
        break;
      case 'uploadCover':
        uploadModalRef.current?.handleOpen()
        break
    }
  }
  /**
   * Delete application with confirmation
   */
  const handleDelete = () => {
    if (!id) {
      return
    }
    deleteApplication(id as string)
      .then(() => {
        goToApplication()
      })
      .catch(() => {
        console.error('Failed to delete application');
      });
  }
  /**
   * Navigate to application list
   */
  const goToApplication = () => {
    navigate('/application', { replace: true })
  }
  /**
   * Format dropdown menu items
   */
  const formatMenuItems = useMemo(() => {
    const permissionCodeOf: Record<string, string> = {
      edit: 'business.application:orchestration:save_config',
      copy: 'business.application:copy_app',
      export: 'business.application:export_app',
      uploadCover: 'business.application:import_app',
      delete: 'business.application:delete',
    };
    const items = (['edit', 'copy', 'export', 'uploadCover', 'delete'] as const)
      .filter((key) => !permissionCodeOf[key] || hasAction(permissionCodeOf[key]))
      .map((key) => ({
        key,
        icon: <div className={`rb:size-4 rb:mr-2 ${menuIcons[key]}`} />,
        danger: key === 'delete',
        label: key === 'uploadCover' ? t('application.uploadCover') : t(`common.${key}`),
      }))
    return items
  }, [t, hasAction])

  return (
    <>
      <PageHeader
        avatarText={application?.name?.trim()[0]}
        avatarClassName={clsx({
          'rb:bg-[#155EEF]': application?.type === 'agent',
          'rb:bg-[#9C6FFF]!': application?.type === 'multi_agent',
          'rb:bg-[#171719]': application?.type.includes('workflow'),
        })}
        title={application?.name || ''}
        operation={source !== 'sharing' && formatMenuItems.length > 0 &&
          <Dropdown
            menu={{ items: formatMenuItems, onClick: handleClick }}
            trigger={['click']}
            placement="bottomRight"
          >
            <div
              className="rb:size-4 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/edit_active.svg')] rb:hover:bg-[url('@/assets/images/edit_hover.svg')]"
            ></div>
          </Dropdown>
        }
        centerContent={<Flex justify="center" className="rb:h-16!">
          <Tabs
            activeKey={activeTab}
            items={formatTabItems}
            onChange={handleChangeTab}
            className={styles.tabs}
          />
        </Flex>}
        extra={!application?.type || (application?.type.includes('workflow') && source !== 'sharing' && activeTab === 'arrangement')
          ? null
          : <Flex justify="flex-end">
            <Flex align="center" gap={8} className="rb:leading-5 rb:text-[14px] rb:text-gray-600 rb:font-regular rb:cursor-pointer" onClick={goToApplication}>
              <div
                className="rb:size-4 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/logout_grey.svg')]"
              ></div>
              {t('common.return')}
            </Flex>
          </Flex>
        }
      />
      <ApplicationModal
        ref={applicationModalRef}
        refresh={refresh}
      />
      <CopyModal ref={copyModalRef} data={application as Application} />
      <UploadModal
        ref={uploadModalRef}
        refresh={refresh}
        id={id as string}
      />
      <SystemVariableModal
        ref={systemVariableModalRef}
        appType={application?.type}
      />
    </>
  );
};

export default ConfigHeader;