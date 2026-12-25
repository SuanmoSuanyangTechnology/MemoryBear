/*
 * @Author: ZhaoYing 
 * @Date: 2026-02-02 15:24:23 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-08-14 18:42:04
 */
/**
 * SearchInput Component
 * 
 * A search input component with debounce and throttle support:
 * - Configurable debounce delay for search optimization
 * - Optional throttle mode for rate limiting
 * - Search icon prefix
 * - Clear button
 * - Internationalized placeholder
 * 
 * @component
 */

import { useState, type FC, useCallback, useEffect, useRef } from 'react';
import { Input, type InputProps } from 'antd';
import { useTranslation } from 'react-i18next';

/** Props interface for SearchInput component */
interface SearchInputProps extends InputProps {
  /** Placeholder text */
  placeholder?: string;
  /** Callback fired when search value changes */
  onSearch?: (value: string) => void;
  /** Debounce delay in milliseconds (default: 300) */
  debounceDelay?: number;
  /** Throttle delay in milliseconds (overrides debounce if set) */
  throttleDelay?: number;
  /** Default input value */
  defaultValue?: string;
  /** Custom styles */
  style?: Record<string, string | number>;
  /** Additional CSS classes */
  className?: string;
  /** Input size */
  size?: InputProps['size']
  /** Maximum length of the input value */
  maxLength?: number;
  hasPrefix?: boolean;
  /** Trigger onSearch immediately when the value is cleared */
  immediateClear?: boolean;
}

/** Search input component with debounce and throttle support */
const SearchInput: FC<SearchInputProps> = ({
  placeholder,
  onSearch,
  debounceDelay = 300,
  throttleDelay,
  defaultValue = undefined,
  className = '',
  variant = 'filled',
  hasPrefix = true,
  immediateClear = false,
  ...props
}) => {
  const { t } = useTranslation();
  const [value, setValue] = useState(defaultValue);
  const timerRef = useRef<number | null>(null);
  const throttleRef = useRef<boolean>(false);
  const lastCallRef = useRef<number>(0);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    };
  }, []);

  /** Debounce function - delays callback execution until after delay period */
  const debounce = useCallback(<T extends (...args: any[]) => void>(callback: T, delay: number) => {
    return (...args: Parameters<T>) => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
      timerRef.current = window.setTimeout(() => {
        timerRef.current = null;
        callback(...args);
      }, delay);
    };
  }, []);

  /** Throttle function - limits callback execution to once per delay period */
  const throttle = useCallback(<T extends (...args: any[]) => void>(callback: T, delay: number) => {
    return (...args: Parameters<T>) => {
      const now = Date.now();
      if (!throttleRef.current && now - lastCallRef.current >= delay) {
        lastCallRef.current = now;
        throttleRef.current = true;
        callback(...args);
        window.setTimeout(() => {
          throttleRef.current = false;
        }, delay);
      }
    };
  }, []);

  /** Handle input change with debounce or throttle based on configuration */
  const handleChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const newValue = e.target.value;
    const wasEmpty = !value;
    setValue(newValue);

    /** Clearing the keyword should refresh the list immediately */
    if (immediateClear && newValue === '' && !wasEmpty) {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
      onSearch?.('');
      return;
    }

    /** Decide whether to use debounce or throttle based on throttleDelay setting */
    if (onSearch) {
      if (throttleDelay) {
        const throttledSearch = throttle(() => {
          onSearch(newValue);
        }, throttleDelay);
        throttledSearch();
      } else {
        const debouncedSearch = debounce(() => {
          onSearch(newValue);
        }, debounceDelay);
        debouncedSearch();
      }
    }
  };

  return (
    <Input
      allowClear
      prefix={hasPrefix ? <div className="rb:size-4 rb:bg-[url('@/assets/images/search.svg')] rb:mr-1"></div> : null}
      placeholder={placeholder || t('user.searchPlaceholder')}
      value={value}
      onChange={handleChange}
      className={className?.includes('rb:w-') ? className : `rb:w-75! ${className}`}
      variant={variant}
      {...props}
    />
  );
};

export default SearchInput;
