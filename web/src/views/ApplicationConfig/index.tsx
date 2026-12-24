import React, { useEffect, useState, useRef } from 'react';
import { useParams, useLocation } from 'react-router-dom';
import { App, Flex } from 'antd'
import { useTranslation } from 'react-i18next'

import { createConfigVersion, type ConfigVersion } from './configVersion'
import { ConfigVersionContext } from './hooks/useConfigVersion'
import ConfigHeader from './components/ConfigHeader'
import type { AgentRef, ClusterRef, WorkflowRef, Config } from './types'
import type { Application } from '@/views/ApplicationManagement/types'
import Agent from './Agent'
import Api from './Api'
import ReleasePage from './ReleasePage'
import Cluster from './Cluster'
import { getApplication, getApplicationConfig, getMultiAgentConfig, getWorkflowConfig } from '@/api/application'
import Workflow from '@/views/Workflow';
import Statistics from './Statistics'
import TestChat from './TestChat'
import type { WorkflowConfig } from '@/views/Workflow/types';
import Logs from './Logs';
import { useI18n } from '@/store/locale'
import { usePermission } from '@/hooks/usePermission';

/** Tab key → tab permission code (kept in sync with ConfigHeader; the sharing test tab has no code and always shows) */
const tabPermissionCode: Record<string, string> = {
  arrangement: 'business.application:orchestration',
  api: 'business.application:api',
  release: 'business.application:publish',
  log: 'business.application:log_annotation',
  statistics: 'business.application:data_stats',
};
const tabKeys = ['arrangement', 'api', 'release', 'log', 'statistics'];
const sharingTabKeys = ['test', 'log', 'api'];

/**
 * Application configuration page component
 * Main container for configuring agents, workflows, multi-agent clusters
 * Manages tabs for arrangement, API, release, and statistics
 */
const ApplicationConfig: React.FC = () => {
  const { id } = useParams()
  return <ApplicationEditor key={id} />
}

const ApplicationEditor: React.FC = () => {
  const { message } = App.useApp()
  const [version, setVersion] = useState<ConfigVersion | null>(null)
  const requestId = useRef(0)
  // Hooks
  const { id, source } = useParams();
  const location = useLocation();
  const { t } = useTranslation()
  const { language } = useI18n()
  const { hasAction, hasTab } = usePermission()
  const canEdit = hasAction('business.application:orchestration:save_config')
  
  // Refs for different application types
  const agentRef = useRef<AgentRef>(null)
  const clusterRef = useRef<ClusterRef>(null)
  const workflowRef = useRef<WorkflowRef>(null)

  // State
  const [application, setApplication] = useState<Application | null>(null);
  const [activeTab, setActiveTab] = useState('arrangement');
  const [, setFeatures] = useState<import('./types').FeaturesConfigForm | undefined>(undefined);

  useEffect(() => {
    const state = location.state as { tab?: string } | null;
    if (state?.tab) {
      setActiveTab(state.tab);
    } else if (source === 'sharing') {
      setActiveTab('test');
    } else {
      setActiveTab('arrangement');
    }
  }, [source, location.state])

  /** Tabs the current user has permission for (filtered by tabPermissionCode + hasTab) */
  const availableTabs = (source === 'sharing' ? sharingTabKeys : tabKeys)
    .filter((key) => !tabPermissionCode[key] || hasTab(tabPermissionCode[key]));
  const availableTabKeys = availableTabs.join(',');

  /** When the active tab lacks permission, switch to the first permitted tab */
  useEffect(() => {
    if (availableTabs.length > 0 && !availableTabs.includes(activeTab)) {
      setActiveTab(availableTabs[0]);
    }
  }, [availableTabKeys, activeTab]);

  const [config, setConfig] = useState<Config | WorkflowConfig | null>(null)
  useEffect(() => {
    if (source === 'sharing' && application?.type) {
      getAppConfig()
    }
  }, [source, application?.type])

  const getAppConfig = () => {
    if (!id || !source || !application?.type) {
      return
    }
    const request = application?.type === 'agent'
      ? getApplicationConfig
      : application?.type === 'multi_agent'
        ? getMultiAgentConfig
        : getWorkflowConfig
    request(id as string).then(res => {
      setConfig(res as Config | WorkflowConfig | null)
    })
  }

  /**
   * Handle tab change with auto-save for arrangement tab
   * @param key - New tab key
   */
  const appRef = application?.type === 'agent' ? agentRef : application?.type === 'multi_agent' ? clusterRef : workflowRef
  const handleChangeTab = async (key: string) => {
    try {
      if (activeTab === 'arrangement' && canEdit) await appRef.current?.handleSave(false)
      if (key === 'arrangement' && !await getApplicationInfo()) return
      setActiveTab(key)
    } catch {
      // Keep the editor mounted when validation or saving fails.
    }
  }

  useEffect(() => {
    getApplicationInfo().catch(() => {})
  }, [id])

  useEffect(() => {
    if (application?.name) {
      const appName = t('memoryBear');
      document.title = `${application.name} - ${appName}`;
    }
  }, [application?.name, language])

  /**
   * Fetch application information
   */
  const getApplicationInfo = async () => {
    if (!id) return
    const current = ++requestId.current
    const detail = await getApplication(id)
    if (current !== requestId.current) return false
    if (detail?.id !== id) {
      message.warning(t('application.configVersionInvalid'))
      return false
    }
    setApplication(detail)
    setVersion(createConfigVersion(detail, getApplication, (saved, config_version) => {
      setApplication(previous => {
        if (!previous) return previous
        return 'app_id' in saved ? { ...previous, config_version } : { ...previous, ...saved }
      })
    }, issue => {
      const content = t(`application.${issue}`)
      message.warning({ key: 'app-config-version', content })
    }))
    return true
  }

  return (
    <ConfigVersionContext.Provider value={version}>
      <Flex vertical className="rb:h-full! rb:min-h-0!">
        <ConfigHeader
          activeTab={activeTab}
          handleChangeTab={handleChangeTab}
          application={application as Application}
          refresh={() => {
            // Importing over an open draft must never give it a newer version.
            if (activeTab !== 'arrangement') getApplicationInfo().catch(() => {})
          }}
          appRef={appRef}
        />
        <div className={`rb:flex-1 rb:min-h-0 rb:overflow-auto ${activeTab === 'arrangement' && application?.type.includes('workflow') ? '' : 'rb:p-3'}`}>
          {availableTabs.includes(activeTab) && (
            <>
              {activeTab === 'arrangement' && application?.type === 'agent' && <Agent ref={agentRef} onFeaturesLoad={setFeatures} />}
              {activeTab === 'arrangement' && application?.type === 'multi_agent' && <Cluster ref={clusterRef} onFeaturesLoad={setFeatures} />}
              {activeTab === 'arrangement' && application?.type.includes('workflow') &&
                <Workflow
                  ref={workflowRef}
                  appType={application?.type}
                />
              }
              {activeTab === 'api' && <Api application={application} />}
              {activeTab === 'release' && application && <ReleasePage data={application} refresh={getApplicationInfo} />}
              {activeTab === 'statistics' && <Statistics application={application} />}
              {activeTab === 'test' && <TestChat application={application} config={config} />}
              {activeTab === 'log' && <Logs application={application as Application} />}
            </>
          )}
        </div>
      </Flex>
    </ConfigVersionContext.Provider>
  );
};

export default ApplicationConfig;
