/*
 * @Description: 
 * @Version: 0.0.1
 * @Author: yujiangping
 * @Date: 2025-11-18 16:27:41
 * @LastEditors: ZhaoYing
 * @LastEditTime: 2026-06-05 13:39:40 
 */
import type { ReactElement } from 'react';
import { Flex } from 'antd';

export interface InfoItem {
  key: string;
  label: string;
  value: string | number | undefined | ReactElement;
  icon?: string;
  /** 在 columns > 1 时是否独占整行（默认占半行） */
  fullWidth?: boolean;
}

interface InfoPanelProps {
  title: string;
  items: InfoItem[];
  className?: string;
  /** 列数，默认 1（单列纵向排列）；大于 1 时按网格分列，label 与 value 仍为上下排列 */
  columns?: number;
}

const InfoPanel = ({ title, items, className = '', columns = 1 }: InfoPanelProps) => {
  const isGrid = columns > 1;

  const renderItem = (item: InfoItem) => (
    <Flex
      key={item.key}
      align="start"
      justify="start"
      gap={8}
      className={isGrid ? (item.fullWidth ? 'rb:col-span-2' : undefined) : 'rb:w-full'}
    >
      {item.icon && <img src={item.icon} className='rb:size-4 rb:mt-0.5' alt="" />}
      <Flex vertical gap={8} className='rb:text-left'>
        <span className='rb:text-gray-500 rb:text-sm'>{item.label}</span>
        <span className='rb:text-gray-800'>{item.value ?? '-'}</span>
      </Flex>
    </Flex>
  );

  return (
    <div className={`rb:w-full ${className}`}>
      <h2 className="rb:font-medium rb:mb-3">{title}</h2>
      {isGrid ? (
        <div className="rb:grid rb:grid-cols-2 rb:gap-x-6 rb:gap-y-6">
          {items.map(renderItem)}
        </div>
      ) : (
        <Flex vertical align="start" gap={24}>
          {items.map(renderItem)}
        </Flex>
      )}
    </div>
  );
};

export default InfoPanel;
