export type MemoryType = 'long' | 'short';
export type SortField = 'default' | 'total' | 'usage' | 'name';
export type SortOrder = 'asc' | 'desc';
/**
 * User memory data structure
 */

export interface Data {
  end_user_id: string;
  end_user: {
    id: string;
    other_name: string;
    label: MemoryType;
    other_id: string;
    write_time: number;
    expire_time: number;
    identity_features: string;
  },
  memory_num: {
    total: number;
    active_count: number;
    memory_limit: number;
  },
  memory_config: {
    memory_config_id: string;
    memory_config_name: string;
  },
  tags: string[];
  is_privacy_mode?: boolean;
}

export interface Query {
  keyword?: string;
  label?: 'long' | 'short';
  is_privacy_mode?: boolean;
  sort?: SortField;
  order?: SortOrder;
}