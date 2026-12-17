import React, { useEffect, useState, useRef } from 'react';
import { useParams, useLocation } from 'react-router-dom';
import { App, Button, Flex, Popconfirm } from 'antd'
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
  const [reloadNeeded, setReloadNeeded] = useState(false)
  const [version, setVersion] = useState<ConfigVersion | null>(null)
  const requestId = useRef(0)
  // Hooks
  const { id, source } = useParams();
  const location = useLocation();
  const { t } = useTranslation()
  const { language } = useI18n()
  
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
      if (activeTab === 'arrangement') await appRef.current?.handleSave(false)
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
    setReloadNeeded(false)
    setApplication(detail)
    setVersion(createConfigVersion(detail, getApplication, (saved, config_version) => {
      setApplication(previous => {
        if (!previous) return previous
        return 'app_id' in saved ? { ...previous, config_version } : { ...previous, ...saved }
      })
    }, issue => {
      const content = t(`application.${issue}`)
      message.warning({ key: 'app-config-version', content })
      if (issue === 'configVersionConflict' || issue === 'configVersionInvalid') setReloadNeeded(true)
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
        {reloadNeeded &&
          <Flex justify="center" className="rb:bg-amber-50 rb:py-1">
            <Popconfirm title={t('application.confirmConfigReload')} onConfirm={() => window.location.reload()}>
              <Button size="small">{t('application.refresh')}</Button>
            </Popconfirm>
          </Flex>
        }
        <div className={`rb:flex-1 rb:min-h-0 rb:overflow-auto ${activeTab === 'arrangement' && application?.type.includes('workflow') ? '' : 'rb:p-3'}`}>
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
        </div>
      </Flex>
    </ConfigVersionContext.Provider>
  );
};

export default ApplicationConfig;
