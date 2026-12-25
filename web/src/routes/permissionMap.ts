/**
 * Tenant-side "frontend route → menu permission code" mapping table.
 * Codes come from the tenant_menus permission catalog's code; paths come from src/routes/routes.json.
 * Detail/edit sub-routes inherit the parent menu permission via path prefix; unregistered routes return null and are let through by the guard.
 *
 * Note: /tool and /skills are internal resource center tabs without their own menu permission code, so they are not registered (guard lets them through).
 * /orders and /upgrade belong to billing management (business.pricing).
 */

export interface RoutePermissionRule {
  path: string
  code: string
  /** Only allow these workspace storage types; omit to allow all */
  storageTypes?: string[]
}

const ROUTE_PERMISSION_RULES: RoutePermissionRule[] = [
  { path: '/index', code: 'tenant.index' },
  { path: '/user-management', code: 'tenant.settings_users' },
  { path: '/model', code: 'tenant.models' },
  { path: '/space', code: 'tenant.space' },
  { path: '/resources', code: 'business.resources' },
  { path: '/community-market', code: 'business.market' },
  { path: '/pricing', code: 'business.pricing' },
  { path: '/orders', code: 'business.pricing' },
  { path: '/upgrade', code: 'business.pricing' },
  { path: '/account', code: 'tenant.account' },
  { path: '/user-memory', code: 'business.user_memory' },
  { path: '/member', code: 'tenant.settings_members' },
  { path: '/memory', code: 'business.memory', storageTypes: ['neo4j'] },
  { path: '/memory-engine', code: 'business.memory', storageTypes: ['neo4j'] },
  { path: '/memory-extraction-engine', code: 'business.memory', storageTypes: ['neo4j'] },
  { path: '/forgetting-engine', code: 'business.memory', storageTypes: ['neo4j'] },
  { path: '/emotion-engine', code: 'business.memory', storageTypes: ['neo4j'] },
  { path: '/reflection-engine', code: 'business.memory', storageTypes: ['neo4j'] },
  { path: '/application', code: 'business.application' },
  { path: '/memory-conversation', code: 'business.memory_verification' },
  { path: '/knowledge-base', code: 'business.knowledge' },
  { path: '/api-key', code: 'tenant.settings_keys' },
  { path: '/space-config', code: 'tenant.space_config' },
  { path: '/prompt', code: 'business.prompt' },
  { path: '/prompt-tuning', code: 'business.prompt_tuning' },
  { path: '/brain-memory', code: 'business.brain_memory', storageTypes: ['neo4j'] },
  { path: '/ontology', code: 'business.ontology_management' },
  { path: '/', code: 'business.home' },
].sort((a, b) => b.path.length - a.path.length)

const PUBLIC_PATHS = ['/login', '/invite-register', '/no-permission', '/no-permission-space', '/conversation', '/chat-box', '/share-chat', '/jump'] as const

const normalize = (path: string): string => (path.startsWith('/') ? path : `/${path}`)

export const isPublicRoute = (pathname: string): boolean =>
  PUBLIC_PATHS.some((path) => pathname === path || pathname.startsWith(`${path}/`))

const matchRouteRule = (pathname: string): RoutePermissionRule | undefined => {
  const current = normalize(pathname)
  return ROUTE_PERMISSION_RULES.find(
    (rule) => current === rule.path || current.startsWith(`${rule.path}/`),
  )
}

export const resolveRoutePermission = (pathname: string): string | null => (
  matchRouteRule(pathname)?.code ?? null
)

export const resolveRouteStorageTypes = (pathname: string): string[] | null => (
  matchRouteRule(pathname)?.storageTypes ?? null
)
