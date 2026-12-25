/**
 * DeprecatedModelsNotice Component
 *
 * Shows a slim single-line notice at the top of space pages when the current
 * workspace binds deprecated models. It can be dismissed for the current visit;
 * it re-appears after refreshing or re-entering the space while deprecated
 * models are still configured.
 */

import { type FC, useEffect, useRef, useState } from 'react';
import { Alert, Button, Flex, Tooltip } from 'antd';
import { CloseOutlined, InfoCircleFilled } from '@ant-design/icons';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import Marquee from 'react-fast-marquee';

import { usePermission } from '@/hooks/usePermission';
import { useUser } from '@/store/user';
import { useWorkspaceModels } from '@/store/workspaceModels';
import { getDeprecatedSpaceModels } from '@/utils/spaceModels';

const DeprecatedModelsNotice: FC<{ className?: string }> = ({ className }) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { user } = useUser();
  const { hasMenu, hasTab, hasAction } = usePermission();
  const config = useWorkspaceModels((state) => state.config);
  const [dismissed, setDismissed] = useState(false);
  const [scrollModels, setScrollModels] = useState(false);
  const listViewportRef = useRef<HTMLDivElement>(null);
  const listMeasureRef = useRef<HTMLSpanElement>(null);

  const workspaceId = user?.current_workspace_id;

  /** Reset the temporary dismissal when switching to another workspace */
  useEffect(() => {
    setDismissed(false);
  }, [workspaceId]);

  const deprecatedModels = getDeprecatedSpaceModels(config);
  const deprecatedListText = deprecatedModels
    .map((item) => t('space.deprecatedModels.item', {
      slot: t(item.labelKey),
      model: item.modelName,
    }))
    .join(t('space.deprecatedModels.separator'));

  /** Scroll the model list only when it overflows the available width */
  useEffect(() => {
    const viewport = listViewportRef.current;
    const measure = listMeasureRef.current;
    if (!viewport || !measure || !deprecatedListText) {
      setScrollModels(false);
      return;
    }
    const updateOverflow = () => {
      setScrollModels(measure.scrollWidth > viewport.clientWidth + 1);
    };
    updateOverflow();
    const observer = new ResizeObserver(updateOverflow);
    observer.observe(viewport);
    return () => observer.disconnect();
  }, [deprecatedListText, dismissed, deprecatedModels.length]);

  if (dismissed || deprecatedModels.length === 0) {
    return null;
  }

  const canManage = hasMenu('tenant.space_config')
    && hasTab('tenant.space_config:models')
    && hasAction('tenant.space_config:models:save_config');

  return (
    <Alert
      type="info"
      showIcon
      icon={<InfoCircleFilled className="rb:text-[13px]! rb:text-[#155EEF]!" />}
      className={`rb:flex rb:items-center rb:min-h-9 rb:mb-3! rb:px-3! rb:py-1.5! rb:rounded-lg! rb:border! rb:border-[rgba(21,94,239,0.25)]! rb:bg-[rgba(21,94,239,0.06)]! rb:shrink-0 ${className || ''}`}
      message={(
        <Tooltip
          title={t('space.deprecatedModels.description')}
          placement="bottomLeft"
          mouseEnterDelay={0.2}
        >
          <div className="rb:flex rb:items-center rb:gap-1 rb:flex-1 rb:min-w-0 rb:overflow-hidden rb:whitespace-nowrap rb:text-[13px] rb:leading-5 rb:cursor-default">
            <span className="rb:text-[#171719] rb:shrink-0">
              {t('space.deprecatedModels.title')}
            </span>
            <div
              ref={listViewportRef}
              className="rb:relative rb:flex-1 rb:min-w-0 rb:overflow-hidden rb:whitespace-nowrap rb:text-[#5B6167]"
            >
              <span
                ref={listMeasureRef}
                aria-hidden="true"
                className="rb:absolute rb:top-0 rb:left-0 rb:w-max rb:invisible rb:pointer-events-none rb:whitespace-nowrap"
              >
                {deprecatedListText}
              </span>
              {scrollModels ? (
                <Marquee pauseOnHover gradient={false}>
                  <span className="rb:pr-12">{deprecatedListText}</span>
                </Marquee>
              ) : (
                <span className="rb:block rb:overflow-hidden rb:text-ellipsis rb:whitespace-nowrap">
                  {deprecatedListText}
                </span>
              )}
            </div>
          </div>
        </Tooltip>
      )}
      action={(
        <Flex align="center" gap={8} className="rb:shrink-0">
          {canManage ? (
            <Button
              size="small"
              type="primary"
              onClick={() => navigate('/space-config')}
              className="rb:shrink-0 rb:text-[12px]!"
            >
              {t('space.deprecatedModels.goReplace')}
            </Button>
          ) : (
            <span className="rb:text-[#5B6167] rb:text-[12px] rb:leading-4 rb:whitespace-nowrap">
              {t('space.deprecatedModels.contactAdmin')}
            </span>
          )}
        </Flex>
      )}
      closable={{
        'aria-label': t('space.deprecatedModels.close'),
        closeIcon: (
          <span className="rb:inline-flex rb:items-center rb:justify-center rb:size-6 rb:rounded rb:text-[#5B6167] rb:hover:bg-[rgba(21,94,239,0.08)] rb:hover:text-[#171719]">
            <CloseOutlined className="rb:text-[12px]!" />
          </span>
        ),
      }}
      onClose={() => setDismissed(true)}
    />
  );
};

export default DeprecatedModelsNotice;
