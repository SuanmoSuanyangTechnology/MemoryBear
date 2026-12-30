import type { SidebarGroup } from '@/api/menu';

export interface MenuNameEntry {
  name: string;
  name_en?: string | null;
}

/** 构建 path -> 名称 映射（来自 /menus 的 groups） */
export const buildMenuNameMap = (
  groups: SidebarGroup[] | null | undefined,
): Record<string, MenuNameEntry> => {
  const map: Record<string, MenuNameEntry> = {};
  (groups ?? []).forEach((group) => {
    (group.menus ?? []).forEach((menu) => {
      if (menu.path) map[menu.path] = { name: menu.name, name_en: menu.name_en };
    });
  });
  return map;
};

/** 按当前语言取 /menus 菜单名；无对应项时返回 null */
export const pickLocalizedMenuName = (
  nameMap: Record<string, MenuNameEntry>,
  path: string | null | undefined,
  language: string,
): string | null => {
  if (!path) return null;
  const entry = nameMap[path];
  if (!entry) return null;
  const name = language === 'en' ? (entry.name_en || entry.name) : entry.name;
  return name || null;
};

/** 按 space_level 过滤 + sort 排序，取 /menus 的分组名称列表 */
export const buildGroupNameList = (
  groups: SidebarGroup[] | null | undefined,
  source: 'space' | 'manage',
): MenuNameEntry[] => {
  const level = source === 'space' ? 'inside' : 'outside';
  return (groups ?? [])
    .filter((group) => group.space_level === level)
    .sort((a, b) => (a.sort ?? 0) - (b.sort ?? 0))
    .map((group) => ({ name: group.name, name_en: group.name_en }));
};
