/** 通用业务图标：统一解析 @redbearai/memory-icons 的名称、历史别名与 SVG 渲染 */
import type { FC } from 'react';
import clsx from 'clsx';
import * as MemoryIcons from '@redbearai/memory-icons';
import type { IconData } from '@redbearai/memory-icons';

export interface IconProps {
  /** 图标库图标名（kebab-case），兼容历史 ios-* 与 -active 后缀 */
  name: string;
  /** 图标尺寸，数字按 px 处理；默认 16 */
  size?: number | string;
  /** 外层 span 的附加类名 */
  className?: string;
  /** 图标主色，默认继承 currentColor */
  color?: string;
  /** 双色图标的第二颜色 */
  color2?: string;
  /** 无障碍标题；传入后图标不再标记 aria-hidden */
  title?: string;
}

/** 图标库按 camelCase 导出，此处按 kebab-case 图标名建立索引 */
const ICON_BY_NAME: Record<string, IconData> = Object.fromEntries(
  MemoryIcons.iconNames.map((name) => {
    const exportName = name.replace(/-([a-z0-9])/g, (_, char: string) => char.toUpperCase());
    return [name, MemoryIcons[exportName as keyof typeof MemoryIcons] as IconData];
  }),
);

/** 将任意历史图标值解析为图标库可用的 IconData，未知值回退到 dashboard */
const resolveIconData = (name: string): IconData => {
  const baseName = name.replace(/-active$/, '');
  return ICON_BY_NAME[baseName]
    ?? MemoryIcons.dashboard;
};

const normalizeSize = (size: number | string): string =>
  typeof size === 'number' ? `${size}px` : size;

const Icon: FC<IconProps> = ({
  name,
  size = 16,
  className,
  color,
  color2,
  title,
}) => (
  <span
    className={clsx('rb:inline-flex rb:items-center rb:justify-center', className)}
    style={{ fontSize: normalizeSize(size), lineHeight: 1 }}
    dangerouslySetInnerHTML={{
      __html: MemoryIcons.toSVG(resolveIconData(name), {
        size: '1em',
        color,
        color2,
        title,
        role: title ? 'img' : undefined,
        'aria-label': title,
        'aria-hidden': title ? undefined : true,
      }),
    }}
  />
);

export default Icon;
