/*
 * @Description: Workspace dropdown - reuse the workspace list (with storage-type tag), support excluding and default selection
 */
/**
 * WorkspaceSelect
 * Reusable workspace dropdown (same list as SwitchSpaceModal): fetches
 * /workspaces, renders each option with a storage-type tag, supports
 * excluding assigned spaces and auto-selecting the first option.
 */

import { useEffect, useMemo, useState } from 'react';
import { Select, Space } from 'antd';
import type { SelectProps } from 'antd';
import { useTranslation } from 'react-i18next';

import { getWorkspaces } from '@/api/workspaces';
import Tag from '@/components/Tag';

export interface WorkspaceItem {
  id: string;
  name: string;
  storage_type?: string;
}

interface WorkspaceSelectProps extends Omit<SelectProps, 'options' | 'value' | 'onChange'> {
  /** Exclude (already assigned) workspace ids */
  excludeIds?: string[];
  /** Auto-select the first workspace when the value is empty */
  autoSelectFirst?: boolean;
  value?: string;
  onChange?: (value: string) => void;
}

const WorkspaceSelect = ({
  excludeIds = [],
  autoSelectFirst = false,
  value,
  onChange,
  ...rest
}: WorkspaceSelectProps) => {
  const { t } = useTranslation();
  const [workspaces, setWorkspaces] = useState<WorkspaceItem[]>([]);

  useEffect(() => {
    getWorkspaces()
      .then((res) => {
        setWorkspaces(Array.isArray(res) ? (res as WorkspaceItem[]) : []);
      })
      .catch(() => {
        setWorkspaces([]);
      });
  }, []);

  const filtered = useMemo(
    () => workspaces.filter((w) => !excludeIds.includes(w.id)),
    [workspaces, excludeIds]
  );

  const options = useMemo(
    () =>
      filtered.map((w) => ({
        value: w.id,
        label: w.name,
        storage_type: w.storage_type,
      })),
    [filtered]
  );

  // Auto-select the first workspace when the value is empty (e.g. opening the create-user drawer)
  useEffect(() => {
    if (autoSelectFirst && !value && filtered.length > 0) {
      onChange?.(filtered[0].id);
    }
  }, [autoSelectFirst, value, filtered, onChange]);

  return (
    <Select
      showSearch
      optionFilterProp="label"
      options={options}
      value={value}
      onChange={onChange}
      optionRender={(option) => {
        const { data } = option;
        return (
          <Space>
            {data.label}
            <Tag color={data.storage_type === 'rag' ? 'processing' : 'warning'}>
              {t(`space.${data.storage_type || 'neo4j'}`)}
            </Tag>
          </Space>
        );
      }}
      {...rest}
    />
  );
};

export default WorkspaceSelect;
