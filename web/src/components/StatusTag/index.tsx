/*
 * @Author: ZhaoYing 
 * @Date: 2026-02-02 15:29:42 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-03-16 11:59:09
 */
/**
 * StatusTag Component
 * 
 * A tag component that displays status with a colored indicator dot.
 * Supports multiple status types with predefined color schemes.
 * 
 * @component
 */

import { type FC, type ReactNode } from 'react'
import { Tag, Flex } from 'antd';
import clsx from 'clsx';

/** Props interface for StatusTag component */
export interface StatusTagProps {
  /** Status type determining the indicator color */
  status: 'success' | 'error' | 'warning' | 'default' | 'lightBlue' | 'purple',
  /** Text to display in the tag */
  text: ReactNode;
  circle?: boolean;
  size?: 'small' | 'default';
  strokeColor?: string;
  className?: string;
}

/** Color mappings for different status types */
const Colors = {
  success: 'rb:bg-[#369F21]',
  error: 'rb:bg-[#FF5D34]',
  warning: 'rb:bg-[#FF8A4C]',
  default: 'rb:bg-[#155EEF]',
  lightBlue: 'rb:bg-[#4DA8FF]',
  purple: 'rb:bg-[#9C6FFF]'
}

/** Status tag component with colored indicator dot */
const StatusTag: FC<StatusTagProps> = ({
  status,
  text,
  circle = false,
  size = 'default',
  strokeColor,
  className,
}) => {
  return (
    <Tag className={clsx("rb:bg-white! rb:border-gray-200! rb:me-0!", className, {
      'rb:rounded-md!': !circle,
      'rb:rounded-full!': circle,
      'rb:text-[12px]!': size === 'small' && !className?.includes('rb:text-['),
    })}>
      <Flex align="center" gap={4} className='rb:text-gray-600 rb:py-px rb:px-2'>
        <span className={clsx('rb:size-1.25 rb:rounded-full', strokeColor || Colors[status])}></span>
        { text }
      </Flex>
    </Tag>
  )
}

export default StatusTag