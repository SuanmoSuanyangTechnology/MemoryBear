import { type FC, useState, useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { Space, Input, Form, App, Flex, Dropdown, Image } from 'antd';
import copy from 'copy-to-clipboard';

import Tag, { type TagProps } from './components/Tag'
import RbCard from '@/components/RbCard/Card'
import { getReleaseList, rollbackRelease, appExport } from '@/api/application'
import ReleaseModal from './components/ReleaseModal'
import ReleaseShareModal from './components/ReleaseShareModal'
import AppSharingModal from './components/AppSharingModal'
import type { Release, ReleaseModalRef, ReleaseShareModalRef, AppSharingModalRef, EmbedWebsiteModalRef } from './types'
import type { Application } from '@/views/ApplicationManagement/types'
import { useWorkflowStore } from '@/store/workflow'
import Empty from '@/components/Empty'
import { formatDateTime } from '@/utils/format';
import Markdown from '@/components/Markdown'
import RbButton from '@/components/RbButton';
import EmbedWebsiteModal from './components/EmbedWebsiteModal'
import PublishAsToolModal from '@/views/ToolManagement/components/PublishAsToolModal'
import type { WorkflowToolItem } from '@/views/ToolManagement/types'
import { getAppAssetsCategoriesUrl } from '@/api/resourceCenter';
import CustomSelect from '@/components/CustomSelect';
import RbMarkdown from '@/components/Markdown';
import { usePermission } from '@/hooks/usePermission';

/**
 * Tag color mapping for release versions
 */
const tagColors: Record<Release['tagKey'], TagProps['color']> = {
  current: 'processing',
  rolledBack: 'warning',
  history: 'default',
}
/**
 * Release page component
 * Manages application version releases, rollbacks, and version history
 * @param data - Application data
 * @param refresh - Function to refresh application data
 */
const ReleasePage: FC<{data: Application; refresh: () => void}> = ({data, refresh}) => {
  const { t, i18n } = useTranslation();
  const { hasAction } = usePermission();
  const { message } = App.useApp()
  const { getCheckResults } = useWorkflowStore()
  const releaseModalRef = useRef<ReleaseModalRef>(null)
  const releaseShareModalRef = useRef<ReleaseShareModalRef>(null)
  const appSharingModalRef = useRef<AppSharingModalRef>(null)
  const [selectedVersion, setSelectedVersion] = useState<Release | null>(null);
  const [releaseList, setReleaseList] = useState<Release[]>([])
  const embedWebsiteModalRef = useRef<EmbedWebsiteModalRef>(null)
  const publishAsToolModalRef = useRef<{ handleOpen: (tool?: WorkflowToolItem) => void; handleClose: () => void }>(null);

  useEffect(() => {
    getData()
  }, [data.id])

  /**
   * Fetch release list data
   */
  const getData = () => {
    refresh()
    getReleaseList(data.id).then(res => {
      const response = res as Release[] || []
      setReleaseList(response)
      setSelectedVersion(response?.[0])
    })
  }
  /**
   * Rollback to selected version
   */
  const handleRollback = () => {
    if (!selectedVersion) return
    rollbackRelease(data.id, selectedVersion.version).then(() => {
      getData()
      message.success(t('common.operateSuccess'))
    })
  }
  const handleExport = () => {
    if (!selectedVersion) return
    appExport(data.id, data.name, { release_id: selectedVersion.id})
  }
  const handleCopy = (id: string) => {
    copy(id)
    message.success(t('common.copySuccess'))
  }
  return (
    <Flex gap={12} className="rb:h-full! rb:overflow-hidden!">
      <Flex gap={12} vertical className="rb:w-101 rb:h-full! rb:overflow-hidden!">
        <div className="rb:px-1">
          <div className="rb:text-[16px] rb:leading-5.5 rb:font-medium">{t('application.versionList')}</div>
          <div className="rb:text-[12px] rb:text-gray-600 rb:leading-4.5">{t('application.versionListDesc')}</div>
        </div>
        <div className="rb:flex-1! rb:overflow-y-auto">
          {releaseList.length === 0
            ? <Empty />
            : <Flex gap={12} vertical>
              {selectedVersion && releaseList.map((version, index) => {
                const tagKey = version.id === data.current_release_id && index === 0
                  ? 'current'
                  : version.id === data.current_release_id
                    ? 'rolledBack' : 'history'
                return (
                  <RbCard
                    key={version.version}
                    title={<>
                      {version.version_name && version.version_name[0].toLocaleLowerCase() === 'v' ? version.version_name : version.version_name ? `v${version.version_name}` : `v${version.version}`}
                      {tagKey && <Tag color={tagColors[tagKey]} className="rb:ml-2">
                        {tagKey}
                      </Tag>}
                    </>}
                    className={clsx("rb:hover:shadow-[0px_2px_8px_0px_rgba(0,0,0,0.2)]! rb:cursor-pointer rb:bg-white", {
                      'rb:border! rb:border-primary-600!': version.id === selectedVersion.id,
                      'rb:border-gray-400 ': version.id !== selectedVersion.id
                    })}
                    headerType="borderless"
                    onClick={() => setSelectedVersion(version)}
                  >
                    {version.release_notes &&
                      <div className="rb:leading-5 rb:line-clamp-2 rb:overflow-hidden rb:text-ellipsis rb:whitespace-nowrap">
                        <Markdown content={version.release_notes} />
                      </div>
                    }
                    <div className="rb:mt-4 rb:text-[12px] rb:text-gray-600 rb:leading-4.5">
                      {t('application.publishedOn')} {formatDateTime(version.published_at, 'YYYY-MM-DD HH:mm:ss')}
                    </div>
                    <div className="rb:text-[12px] rb:text-gray-600 rb:leading-4.5">
                      {t('application.publisher')}: {version.publisher_name}
                    </div>
                  </RbCard>
                )
              })}
            </Flex>
          }
        </div>
      </Flex>
      <Form layout="vertical" className="rb:overflow-y-auto rb:flex-1 rb:h-full! rb:overflow-hidden!">
        <Flex vertical className="rb:h-full! rb:overflow-hidden!">
          <Flex align="center" className={clsx("rb:leading-6.5! rb:text-[18px] rb:font-medium rb:mb-4.75!", {
            'rb:justify-between': selectedVersion,
            'rb:justify-end': !selectedVersion
          })}>
            {selectedVersion && t('application.detailsOfVersion', { version: selectedVersion.version_name && selectedVersion.version_name[0].toLocaleLowerCase() === 'v' ? selectedVersion.version_name : selectedVersion.version_name ? `v${selectedVersion.version_name}` : selectedVersion.version ? `v${selectedVersion.version}` : '-' })}

            <Space size={10}>
              {selectedVersion && <>
                {data?.type && hasAction('business.application:export_app') && <RbButton onClick={handleExport}>{t('common.export')}</RbButton>}
                {data.current_release_id !== selectedVersion.id && hasAction('business.application:publish:rollback') && <RbButton onClick={handleRollback}>{t('application.willRollToThisVersion')}</RbButton>}
                {data?.type !== 'pure_workflow' && <>
                  {hasAction('business.application:publish:share') && <RbButton type="primary" ghost onClick={() => releaseShareModalRef.current?.handleOpen()}>{t('application.share')}</RbButton>}
                  {hasAction('business.application:publish:embed_site') && <RbButton type="primary" ghost onClick={() => embedWebsiteModalRef.current?.handleOpen()}>{t('application.embedWebsite')}</RbButton>}
                </>}
                {hasAction('business.application:publish:sharing') && <RbButton type="primary" ghost onClick={() => appSharingModalRef.current?.handleOpen()}>{t('application.sharing')}</RbButton>}
              </>}
              {data?.type === 'pure_workflow'
                ? (hasAction('business.application:publish:publish') || hasAction('business.application:publish:publish_tool')) && <Dropdown
                    menu={{ items: [
                      ...(hasAction('business.application:publish:publish') ? [{ label: t('application.release'), key: 'release',
                        onClick: async () => {
                          const errors = getCheckResults(data.id)
                          if (errors.length) {
                            message.error(t('workflow.checkListHasErrors'))
                            return
                          }
                          releaseModalRef.current?.handleOpen(releaseList.find(version => version.id === data.current_release_id))
                        }
                      }] : []),
                      ...(hasAction('business.application:publish:publish_tool') ? [{ label: t('tool.publishAsTool'), key: 'publishAsTool',
                        disabled: !selectedVersion,
                        onClick: () => {
                          publishAsToolModalRef.current?.handleOpen({
                            name: data.name
                          } as WorkflowToolItem)
                        }
                      }] : []),
                    ] }}
                  >
                    <RbButton type="primary" >{t('application.release')}</RbButton>
                  </Dropdown>
                : hasAction('business.application:publish:publish') && <RbButton type="primary" onClick={() => releaseModalRef.current?.handleOpen(releaseList.find(version => version.id === data.current_release_id))}>{t('application.release')}</RbButton>
              }
            </Space>
          </Flex>
          {selectedVersion && 
            <Flex gap={16} vertical className="rb:flex-1! rb:overflow-y-auto">
              <RbCard
                title={() => <Flex>{t('application.VersionInformation')}
                  <Flex align="center" className="rb:text-gray-600 rb:text-[12px]">
                    (ID: {selectedVersion.id}
                      <div className="rb:size-4.5 rb:ml-1 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/common/copy_dark.svg')]"
                        onClick={() => handleCopy(selectedVersion.id)}
                      ></div>
                    )
                  </Flex>
                </Flex>}
                headerType="borderless"
              >
                <div className="rb:grid rb:grid-cols-3 rb:gap-4">
                  <Form.Item label={t('application.releaseTime')} className="rb:mb-0!">
                    <Input value={formatDateTime(selectedVersion.published_at, 'YYYY-MM-DD HH:mm:ss')} disabled />
                  </Form.Item>
                  <Form.Item label={t('application.lastUpdateTime')} className="rb:mb-0!">
                    <Input value={formatDateTime(selectedVersion.updated_at, 'YYYY-MM-DD HH:mm:ss')} disabled />
                  </Form.Item>
                  <Form.Item label={t('application.editor')} className="rb:mb-0!">
                    <Input value={selectedVersion.publisher_name} disabled />
                  </Form.Item>
                  <Form.Item label={t('application.customTitle')} className="rb:mb-0!">
                    <Input value={selectedVersion.name || '-'} disabled />
                  </Form.Item>
                  <Form.Item label={t('application.customIcon')} className="rb:mb-0!">
                    {selectedVersion.icon
                      ? <Image
                        src={selectedVersion.icon}
                        alt={selectedVersion.name || '-'}
                        height={32}
                      />
                      : <Input value={t('application.noIcon')} disabled />
                    }
                  </Form.Item>
                  <Form.Item
                    label={t('application.category')}
                    rules={[
                      { required: true, message: t('common.pleaseSelect') },
                    ]}
                    className="rb:mb-0!"
                  >
                    <CustomSelect
                      value={selectedVersion.categories}
                      url={getAppAssetsCategoriesUrl}
                      hasAll={false}
                      mode="multiple"
                      valueKey="code"
                      disabled
                      placeholder={t('application.categoryPlaceholder')}
                      labelKey={i18n.language === 'zh' ? 'name' : 'name_en'}
                    />
                  </Form.Item>
                </div>
              </RbCard>

              {selectedVersion.setup_steps &&
                <RbCard
                  title={t('application.setupSteps')}
                  headerType="borderless"
                >
                  <RbMarkdown content={selectedVersion.setup_steps} />
                </RbCard>
              }

              {selectedVersion.usage_examples && selectedVersion.usage_examples?.length > 0 &&
                <RbCard
                  title={t('application.usageExamples')}
                  headerType="borderless"
                >
                  <Flex vertical gap={12}>
                    {selectedVersion.usage_examples.map((example, index) => (
                      <div key={index} className="rb:leading-4 rb:py-3! rb:px-4! rb-border rb:rounded-lg">
                        {index + 1}. {example}
                      </div>
                    ))}
                  </Flex>
                </RbCard>
              }

              {/* Logs */}
              <RbCard
                title={t('application.changeLog')}
                headerType="borderless"
              >
                {selectedVersion && (
                  <RbCard
                    headerType="borderless"
                    title={<div className="rb:text-[14px]">{formatDateTime(selectedVersion.published_at, 'YYYY-MM-DD HH:mm:ss')}</div>}
                    extra={<span className="rb:text-[12px] rb:text-gray-600 rb:leading-4">{selectedVersion.publisher_name}</span>}
                    bodyClassName="rb:pt-0! rb:pb-3! rb:px-4!"
                    variant="outlined"
                  >
                    {selectedVersion.release_notes &&
                      <div className="rb:font-regular rb:text-gray-600 rb:leading-4">
                        <Markdown content={selectedVersion.release_notes} />
                      </div>
                    }
                  </RbCard>
                )}
              </RbCard>
            </Flex>
          }
        </Flex>
      </Form>
      <ReleaseModal
        data={data}
        ref={releaseModalRef}
        refreshTable={getData}
      />
      <ReleaseShareModal
        ref={releaseShareModalRef}
        version={selectedVersion}
      />
      <AppSharingModal
        ref={appSharingModalRef}
        appId={data.id}
        version={selectedVersion}
      />
      <EmbedWebsiteModal
        ref={embedWebsiteModalRef}
        version={selectedVersion}
      />
      <PublishAsToolModal
        ref={publishAsToolModalRef}
      />
    </Flex>
  );
}
export default ReleasePage;