/**
 * Permission helpers for the Model Management page.
 * Actions are flat under the `tenant.models` menu (no tabs).
 */

import { usePermission } from '@/hooks/usePermission';

export const MODEL_ACTION_CODES = {
  addModel: 'tenant.models:add_model',
  customModel: 'tenant.models:custom_model',
  manageGroup: 'tenant.models:manage_group',
  createConnection: 'tenant.models:create_connection',
  updateConnection: 'tenant.models:update_connection',
  deleteConnection: 'tenant.models:delete_connection',
  fetchModels: 'tenant.models:fetch_models',
  deleteModel: 'tenant.models:delete_model',
} as const;

export const useModelPermissions = () => {
  const { hasAction } = usePermission();
  const canViewCustomModels = hasAction(MODEL_ACTION_CODES.customModel);
  const canManageGroups = hasAction(MODEL_ACTION_CODES.manageGroup);

  return {
    canAddModel: hasAction(MODEL_ACTION_CODES.addModel),
    canViewCustomModels,
    canManageGroups,
    canCreateConnection: canViewCustomModels && hasAction(MODEL_ACTION_CODES.createConnection),
    canEditConnection: canViewCustomModels && hasAction(MODEL_ACTION_CODES.updateConnection),
    canDeleteConnection: canViewCustomModels && hasAction(MODEL_ACTION_CODES.deleteConnection),
    canEditModel: canViewCustomModels && hasAction(MODEL_ACTION_CODES.updateConnection),
    canDeleteModel: canViewCustomModels && hasAction(MODEL_ACTION_CODES.deleteModel),
    canFetchModels: canViewCustomModels && hasAction(MODEL_ACTION_CODES.fetchModels),
    canReadModelConfigs: canViewCustomModels || canManageGroups,
  };
};

export default useModelPermissions;
