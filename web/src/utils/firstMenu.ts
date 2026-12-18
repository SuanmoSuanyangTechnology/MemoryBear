import menuJson from '@/store/menuData';
import { resolveRoutePermission } from '@/routes/permissionMap';

interface FlatMenuEntry {
  path: string;
}

/**
 * Depth-first flatten leaf menus in sidebar render order (group order + submenu order),
 * skipping display=false entries and group nodes (type === 'group').
 */
function flattenMenus(list: unknown[] | undefined, acc: FlatMenuEntry[] = []): FlatMenuEntry[] {
  for (const raw of list ?? []) {
    const item = raw as { path?: string; type?: string; display?: boolean; subs?: unknown[] } | null | undefined;
    if (!item) continue;
    const isLeaf = !!item.path && item.type !== 'group' && item.display !== false;
    if (isLeaf) acc.push({ path: item.path as string });
    if (Array.isArray(item.subs)) flattenMenus(item.subs, acc);
  }
  return acc;
}

/**
 * Return the first "accessible" menu path in the given context (space = inside a space / manage = outside).
 * - Permission checks match the sidebar: unregistered paths are let through; registered paths require hasMenu to match.
 * - Return null when no menu is accessible, letting the caller fall back to the default home page.
 */
export function resolveFirstAccessibleMenu(
  source: 'space' | 'manage',
  hasMenu: (code: string) => boolean,
): string | null {
  const menus = flattenMenus(menuJson[source] ?? []);
  for (const menu of menus) {
    const code = resolveRoutePermission(menu.path);
    if (!code || hasMenu(code)) return menu.path;
  }
  return null;
}
