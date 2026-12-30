import type { ReactElement } from 'react';
import { Flex } from 'antd';
import clsx from 'clsx';

export interface InfoItem {
  key: string;
  label: string;
  value: string | number | undefined | ReactElement;
  icon?: string;
  /** Span the full row in multi-column layouts */
  fullWidth?: boolean;
}

interface InfoPanelProps {
  title: string;
  items: InfoItem[];
  className?: string;
  titleClassName?: string;
  /** Number of columns (default: 1) */
  columns?: number;
  size?: 'small' | 'default';
}

const InfoPanel = ({ title, items, className = '', titleClassName, columns = 1, size = 'default' }: InfoPanelProps) => {
  const isGrid = columns > 1;

  return (
    <div className={`rb:w-full ${className}`}>
      <h2 className={clsx("rb:text-lg rb:font-medium rb:mb-3", titleClassName)}>{title}</h2>
      <div
        className={isGrid ? 'rb:grid' : 'rb:flex rb:flex-col rb:gap-6'}
        style={isGrid ? {
          gridTemplateColumns: columns === 2 ? 'minmax(0, 3fr) minmax(0, 2fr)' : `repeat(${columns}, minmax(0, 1fr))`,
          columnGap: 24,
          rowGap: 12,
        } : undefined}
      >
        {items.map((item) => (
          <Flex
            key={item.key}
            align="start"
            justify="start"
            gap={8}
            className={clsx('rb:w-full rb:min-w-0', isGrid && item.fullWidth && 'rb:col-span-full')}
          >
            {item.icon && <img src={item.icon} className='rb:size-4 rb:mt-0.5' alt="" />}
            <Flex vertical gap={8} className='rb:text-left rb:min-w-0'>
              <span className={clsx('rb:text-gray-500', size === 'small' ? 'rb:text-[12px]': 'rb:text-sm')}>{item.label}</span>
              <span className={clsx('rb:text-gray-800', isGrid && 'rb:font-medium rb:wrap-break-word', size === 'small' ? 'rb:text-[12px]': 'rb:text-sm')}>{item.value ?? '-'}</span>
            </Flex>
          </Flex>
        ))}
      </div>
    </div>
  );
};

export default InfoPanel;
