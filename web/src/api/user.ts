/*
 * @Author: ZhaoYing 
 * @Date: 2026-02-03 14:00:23 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-04-14 18:36:01
 */
import { request } from '@/utils/request'
import type { CreateModalData, ChangeEmailModalForm } from '@/views/UserManagement/types'
import { cookieUtils } from '@/utils/request'

// User info
export const getUsers = () => {
  return request.get('/users')
}
// User list
export const getUserListUrl = '/users/superusers'
// User detail
export const getUserDetail = (user_id: string) => {
  return request.get(`/users/${user_id}`)
}
// User's workspace permissions (list of { workspace_id, name, role })
export const getUserWorkspaces = (user_id: string) => {
  return request.get(`/users/${user_id}/workspaces`)
}
// Assign a workspace to an existing user
export const assignWorkspace = (user_id: string, data: { workspace_id: string; role: 'manager' | 'member' }) => {
  return request.post(`/users/${user_id}/workspaces`, data)
}
// Login
export const loginUrl = '/token'
export const login = (data: { email: string; password: string; invite?: string; username?: string }) => {
  return request.post(loginUrl, data)
}
// Refresh token
export const refreshTokenUrl = '/refresh'
export const refreshToken = () => {
  return request.post(refreshTokenUrl, { refresh_token: cookieUtils.get('refreshToken') })
}
// Reset password
export const changePassword = (data: { user_id: string; new_password: string }) => {
  return request.put('/users/admin/change-password', data)
}
// Verify password
export const verifyPassword = (data: { password: string }) => {
  return request.post('/users/verify_pwd', data)
}
// Disable user
export const deleteUser = (user_id: string) => {
  return request.delete(`/users/${user_id}`)
}
// Enable user
export const enableUser = (user_id: string) => {
  return request.post(`/users/${user_id}/activate`)
}
// Create user
export const addUser = (data: CreateModalData) => {
  return request.post('/users/superuser', data)
}
// Logout
export const logoutUrl = '/logout'
export const logout = () => {
  return request.post(logoutUrl)
}
// Send email verification code
export const sendEmailCode = (data: { email: string }) => {
  return request.post('/users/send-email-code', data)
}
// Verify code and change email
export const changeEmail = (data: ChangeEmailModalForm) => {
  return request.put('/users/change-email', data)
}

// Get tenant package information
export const getTenantSubscription = () => {
  return request.get('/tenant/subscription')
}
// Resource usage overview
export const getQuotaUsage = () => {
  return request.get('/tenants/quota/usage')
}