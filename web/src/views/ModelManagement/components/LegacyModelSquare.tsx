/**
 * Legacy model plaza used when the private package is unavailable.
 * Reproduces the original model plaza powered by `GET /models/model_plaza`:
 * provider pills, provider cards with description, type/official tags,
 * add count and the legacy add action.
 */

import { useCallback, useEffect, useMemo, useState, type FC, type ReactNode } from 'react';
import { App, Button, Flex, Space, Tooltip } from 'antd';
import { UsergroupAddOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import { addModelPlaza, getModelPlaza } from '@/api/models';
import RbCard from '@/components/RbCard';
import PageEmpty from '@/components/Empty/PageEmpty';
import SearchInput from '@/components/SearchInput';
import Tag from '@/components/Tag';
import { useModelPermissions } from '../hooks/useModelPermissions';
import { plazaCls } from '../plazaStyles';
import { formatModelType, getListLogoUrl, getModelDisplayName } from '../utils';
import type { ModelPlaza, ModelPlazaItem } from '../types';
import { ModelCardSkeletonGrid } from './ModelCardSkeleton';

interface LegacyModelSquareProps {
  /** Extra header actions rendered next to the search box (e.g. custom models / model groups entries). */
  actions?: ReactNode;
}

const LegacyModelSquare: FC<LegacyModelSquareProps> = ({ actions }) => {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const { canAddModel } = useModelPermissions();
  const [list, setList] = useState<ModelPlaza[]>([]);
  const [keyword, setKeyword] = useState('');
  const [activeProvider, setActiveProvider] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [addingId, setAddingId] = useState<string | null>(null);

  const loadList = useCallback((search?: string, keepProvider = false) => {
    setLoading(true);
    return getModelPlaza(search ? { search } : {})
      .then((res) => {
        const response = (res as ModelPlaza[]) || [];
        setList(response);
        setActiveProvider((current) => {
          if (keepProvider && current && response.some(item => item.provider === current)) {
            return current;
          }
          return response[0]?.provider || null;
        });
      })
      .catch(() => undefined)
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    loadList(keyword.trim() || undefined, Boolean(keyword.trim()));
  }, [keyword, loadList]);

  const activeModels = useMemo<ModelPlazaItem[]>(
    () => list.find(item => item.provider === activeProvider)?.models ?? [],
    [list, activeProvider],
  );

  const handleAdd = (item: ModelPlazaItem) => {
    if (addingId) return;
    setAddingId(item.id);
    addModelPlaza(item.id)
      .then(() => {
        message.success(`${getModelDisplayName(item)}${t('modelNew.addSuccess')}`);
        return loadList(keyword.trim() || undefined, true);
      })
      .catch(() => undefined)
      .finally(() => setAddingId(null));
  };

  const canAdd = canAddModel;

  return (
    <section className={plazaCls.plaza} aria-label={t('modelNew.square')}>
      <header className={plazaCls.header}>
        <div className={plazaCls.titleGroup}>
          <h1 className={plazaCls.title}>{t('modelNew.square')}</h1>
        </div>
        <Flex gap={10} className={plazaCls.headerActions}>
          <SearchInput
            maxLength={50}
            variant="outlined"
            defaultValue=""
            immediateClear
            placeholder={t('modelNew.squareSearchPlaceholder')}
            onSearch={(value) => setKeyword(value.trim())}
            className="rb:w-60!"
          />
          {actions}
        </Flex>
      </header>

      {loading && list.length === 0 ? (
        <div className="rb:flex-1 rb:min-h-0 rb:overflow-y-auto">
          <ModelCardSkeletonGrid count={6} gridClassName="rb:grid rb:grid-cols-3 rb:gap-4" />
        </div>
      ) : list.length === 0 ? (
        <PageEmpty />
      ) : (
        <>
          <Flex wrap gap={8} className="rb:mb-3! rb:shrink-0">
            {list.map(vo => (
              <button
                key={vo.provider}
                type="button"
                className={clsx(
                  'rb:border rb:border-gray-200 rb:rounded-full rb:px-2 rb:py-1 rb:cursor-pointer rb:transition-colors',
                  {
                    'rb:text-white rb:bg-primary-600 rb:border-primary-600': activeProvider === vo.provider,
                    'rb:text-gray-900 rb:bg-white': activeProvider !== vo.provider,
                  },
                )}
                onClick={() => setActiveProvider(vo.provider)}
              >
                {String(vo.provider).charAt(0).toUpperCase() + String(vo.provider).slice(1)}
              </button>
            ))}
          </Flex>

          <div className="rb:flex-1 rb:min-h-0 rb:overflow-y-auto">
            {activeModels.length === 0 ? (
              <PageEmpty />
            ) : (
              <div className="rb:grid rb:grid-cols-3 rb:gap-4">
                {activeModels.map((item) => {
                  const displayName = getModelDisplayName(item);
                  const tags = item.tags ?? [];
                  return (
                    <RbCard
                      key={item.id}
                      avatarUrl={getListLogoUrl(item.provider, item.logo)}
                      avatarText={displayName?.[0]}
                      title={(
                        <Flex justify="space-between" gap={16}>
                          <Flex vertical gap={6} className="rb:min-w-0 rb:flex-1">
                            <Tooltip title={displayName}>
                              <div className="rb:wrap-break-word rb:line-clamp-1">{displayName}</div>
                            </Tooltip>
                            <Space size={8} className="rb:mt-1!">
                              <Tag>{formatModelType(item.type)}</Tag>
                              {item.is_official && (
                                <Tag color="success">{t('modelNew.official')}</Tag>
                              )}
                            </Space>
                          </Flex>
                          {canAdd && (
                            <Button
                              size="small"
                              disabled={item.is_added || item.is_deprecated || addingId === item.id}
                              loading={addingId === item.id}
                              onClick={() => handleAdd(item)}
                            >
                              {item.is_deprecated ? t('modelNew.deprecated') : '+'}
                            </Button>
                          )}
                        </Flex>
                      )}
                      isNeedTooltip={false}
                      footer={(
                        <Flex justify="space-between" align="center" className="rb:text-gray-600 rb:text-[12px]">
                          @{String(item.provider).charAt(0).toUpperCase() + String(item.provider).slice(1)}
                          <Space size={4}>
                            <UsergroupAddOutlined />
                            {item.add_count}
                          </Space>
                        </Flex>
                      )}
                    >
                      <Tooltip title={item.description}>
                        <div className="rb:h-10 rb:leading-5 rb:wrap-break-word rb:line-clamp-2">
                          {item.description}
                        </div>
                      </Tooltip>

                      <Flex gap={8} wrap align="center" className="rb:mt-2!">
                        <Flex gap={6}>
                          {tags.slice(0, 2).map((tag, i) => (
                            <div
                              key={i}
                              className="rb:bg-gray-100 rb:rounded-md rb:py-px rb:px-1 rb:text-[12px] rb:leading-4.5"
                            >
                              {tag}
                            </div>
                          ))}
                        </Flex>
                        {tags.length > 2 && (
                          <Tooltip
                            title={(
                              <Flex wrap gap={6}>
                                {tags.slice(2).map((tag, i) => (
                                  <div
                                    key={i}
                                    className="rb:bg-gray-100 rb:rounded-md rb:py-px rb:px-1 rb:text-[12px] rb:leading-4.5 rb:text-gray-900"
                                  >
                                    {tag}
                                  </div>
                                ))}
                              </Flex>
                            )}
                            color="white"
                            placement="bottom"
                          >
                            <div className="rb:bg-gray-100 rb:rounded-md rb:py-px rb:px-1 rb:text-[12px] rb:leading-4.5">
                              +{tags.length - 2}
                            </div>
                          </Tooltip>
                        )}
                      </Flex>
                    </RbCard>
                  );
                })}
              </div>
            )}
          </div>
        </>
      )}
    </section>
  );
};

export default LegacyModelSquare;
