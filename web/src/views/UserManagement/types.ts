/**
 * Space summary for a user (from superuser list API)
 */
export interface SpaceSummary {
  workspace_id: string;
  name: string;
  role: 'manager' | 'member';
  /** Member relationship ID (for change role / remove), returned by the user's workspace permissions API */
  member_id?: string;
}

/**
 * User data type
 */
export interface User {
  username: string;
  email: string;
  id: string;
  is_active: boolean;
  is_superuser: boolean;
  created_at: string | number;
  last_login_at: string | number | null;
  current_workspace_id?: string;
  current_workspace_name?: string;
  role: 'member' | 'manager' | null;
  permissions: string[];
  space_summary?: SpaceSummary[];
  [key: string]: unknown;
}

/**
 * User detail data type (user detail drawer)
 */
export interface UserDetail {
  id: string;
  username: string;
  email: string;
  is_active: boolean;
  is_superuser: boolean;
  created_at: string | number;
  last_login_at: string | number | null;
  current_workspace_id?: string;
  current_workspace_name?: string;
  role?: 'manager' | 'member' | null;
  preferred_language?: string;
  phone?: string;
  permissions?: string[];
}

/**
 * User's workspace permission (user detail -> space permissions)
 */
export interface UserWorkspace {
  workspace_id: string;
  name: string;
  role: 'manager' | 'member';
  /** Member relationship ID (for change role / remove) */
  member_id?: string;
}

/**
 * Create user request body (POST /users/superuser)
 * One endpoint serves three roles, decided by `role`:
 * - tenant_admin (default): create tenant admin, `is_superuser=true`, no workspace_id
 * - manager / member: create account + write the space member relation, workspace_id required
 */
export interface CreateUserParams {
  username: string;
  email: string;
  password: string;
  role?: 'tenant_admin' | 'manager' | 'member' | null;
  workspace_id?: string | null;
}
/**
 * Component exposed methods interface
 */
export interface CreateModalRef {
  handleOpen: () => void;
}
/**
 * Reset password modal ref interface
 */
export interface ResetPasswordModalRef {
  handleOpen: (user: User) => void;
}
/**
 * Verify password modal ref interface
 */
export interface VerifyPasswordModalRef {
  handleOpen: () => void;
}

/**
 * Check password modal ref interface
 */
export interface CheckPasswordModalRef {
  handleOpen: () => void;
  handleClose: () => void;
}

/**
 * Change email modal ref interface
 */
export interface ChangeEmailModalRef {
  handleOpen: () => void;
}

/**
 * Change email form data type
 */
export interface ChangeEmailModalForm {
  new_email: string;
  code: string;
}

/**
 * Create user form data type (user management page)
 */
export interface CreateUserFormData {
  username: string;
  email: string;
  password: string;
  role: 'tenant_admin' | 'manager' | 'member';
  workspace_id?: string;
}

/**
 * User detail drawer ref interface
 */
export interface UserDetailDrawerRef {
  open: (user: User) => void;
}

/**
 * Assign workspace modal ref interface
 */
export interface AssignWorkspaceModalRef {
  open: (
    userId: string,
    username: string,
    email: string,
    excludeWorkspaceIds: string[],
    onSuccess?: () => void
  ) => void;
}

/**
 * Change role modal ref interface
 */
export interface ChangeRoleModalRef {
  open: (workspace: UserWorkspace, username: string, onSuccess?: () => void) => void;
}