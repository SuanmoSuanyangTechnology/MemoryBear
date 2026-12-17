/*
 * @Author: ZhaoYing 
 * @Date: 2026-04-14 11:43:57 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-04-21 15:44:13
 */
export const MAX_ITEMS = 50
export const MAX_SHARES = 120
export const MAX_QUANTITY = 100
export const MAX_PLAN_CYCLES = 100
export const MAX_YEARS = 10
export const CART_LIMITS = { items: MAX_ITEMS, packs: MAX_SHARES }

export const billingUnits = [
  {
    key: 'workspace_quota',
    unit: 'pcs', placeholder: 'numberPlaceholder',
    icon: 'space',
  },
  {
    key: 'skill_quota',
    unit: 'pcs', placeholder: 'numberPlaceholder',
    icon: 'skill',
  },
  {
    key: 'app_quota',
    unit: 'pcs', placeholder: 'numberPlaceholder',
    icon: 'app',
  },
  {
    key: 'knowledge_capacity_quota',
    unit: 'GB', placeholder: 'numberPlaceholder',
    icon: 'knowledge',
  },
  {
    key: 'memory_engine_quota',
    unit: 'pcs', placeholder: 'numberPlaceholder',
    icon: 'memory_config',
  },
  {
    key: 'end_user_quota',
    unit: 'pcs', placeholder: 'numberPlaceholder',
    icon: 'end_user',
  },
  {
    key: 'end_user_memory_limit',
    unit: 'memoryEntries', placeholder: 'numberPlaceholder',
    icon: 'user_memory_limit',
  },
  {
    key: 'pre_user_memory_write_qps_limit',
    unit: 'ops', placeholder: 'numberPlaceholder',
    icon: 'memory_write_qps',
  },
  {
    key: 'ontology_project_quota',
    unit: 'pcs', placeholder: 'numberPlaceholder',
    icon: 'ontology',
  },
  {
    key: 'model_quota',
    unit: 'pcs', placeholder: 'numberPlaceholder',
    icon: 'model',
  },
  {
    key: 'api_ops_rate_limit',
    unit: 'ops', placeholder: 'numberPlaceholder',
    icon: 'api_ops',
  },
]

export const getUnit = (key: string) => {
  return billingUnits.find((item) => item.key === key)?.unit || key;
}
