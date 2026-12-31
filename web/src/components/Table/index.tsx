/*
 * @Author: ZhaoYing 
 * @Date: 2026-02-02 15:29:46 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-05-26 10:52:44
 */
/**
 * RbTable Component
 * 
 * A table component with built-in pagination and API integration:
 * - Automatic data fetching from API
 * - Pagination with customizable page size
 * - Row selection support
 * - Custom empty state
 * - Configurable scroll behavior
 * - Exposes loadData and getList methods via ref
 * 
 * @component
 */

import { useState, useEffect, useRef, useCallback, forwardRef, useImperativeHandle } from 'react';
import { Table, Flex } from 'antd';
import type { TableProps } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { useTranslation } from 'react-i18next';

import { request } from '@/utils/request';
import Empty from '@/components/Empty';

interface TablePaginationConfig { pagesize?: number; page?: number; }

/** Props interface for Table component */
interface TableComponentProps<T = Record<string, unknown>, Q = Record<string, unknown>> extends Omit<TableProps<T>, 'pagination'> {
  /** Table column definitions */
  columns: ColumnsType<T>;
  /** API endpoint URL for data fetching */
  apiUrl?: string;
  /** Query parameters for API request */
  apiParams?: Q;
  /** Pagination configuration or boolean to enable/disable */
  pagination?: boolean | TablePaginationConfig;
  /** Key to use for row identification */
  rowKey: string | ((record: T) => string);
  /** Row selection configuration */
  rowSelection?: TableProps<T>['rowSelection'];
  /** Initial data to display (used when no API) */
  initialData?: T[];
  /** Size of empty state icon */
  emptySize?: number;
  /** Custom empty state text */
  emptyText?: string;
  /** Whether to enable scroll */
  isScroll?: boolean;
  /** Custom horizontal scroll width */
  scrollX?: number | string | true;
  /** Custom vertical scroll height */
  scrollY?: number | string;
  /** Key name for current page in API params */
  currentPageKey?: string;
  /** Auto fill parent container height, tbody scrolls when content overflows */
  fillHeight?: boolean;
  /** 页面可在不重置分页、滚动位置和选择的前提下展示最新行。 */
  projectRows?: (rows: T[]) => T[];
  onLoad?: (res: any) => void;
  /** Retry the failed page with the same query and page size. */
  onLoadError?: (retry: () => void) => void;
}

/** Ref methods exposed to parent component */
export interface TableRef {
  /** Reload data from first page */
  loadData: () => void;
  /** Fetch data with specific pagination */
  getList: (pageData: TablePaginationConfig) => void;
  /** Merge partial rows (matched by rowKey) into the current data without paging */
  updateRows: (items: any[]) => void;
}

/** Filter out empty or invalid parameters from API request */
const dealSo = (params: any) => {
  const so: any = {}
  Object.keys(params).forEach(key => {
    if (params[key] === '' || (Array.isArray(params[key]) && params[key].length === 0)) {
      return
    }
    so[key] = params[key]
  })

  return so
}

/** Table component with pagination and API integration */
const RbTable = forwardRef(<T = Record<string, unknown>, Q = Record<string, unknown>>({
  columns,
  apiUrl,
  apiParams,
  pagination = true,
  rowKey,
  rowSelection,
  initialData,
  emptySize = 160,
  emptyText,
  isScroll = true,
  scrollX,
  scrollY,
  currentPageKey = 'page',
  fillHeight = false,
  onLoad,
  onLoadError,
  projectRows,
  ...props
}: TableComponentProps<T, Q>, ref: React.Ref<TableRef>) => {
  const { t } = useTranslation();
  const [data, setData] = useState<T[]>(initialData || [])
  const [loading, setLoading] = useState(false)
  const [currentPagination, setCurrentPagination] = useState({
    page: 1,
    pagesize: typeof pagination === 'object' ? (pagination.pagesize || 20) : 20,
  });
  const [total, setTotal] = useState(0);
  const wrapperRef = useRef<HTMLDivElement>(null)
  const [computedScrollY, setComputedScrollY] = useState<number | undefined>(undefined)
  const debounceTimerRef = useRef<number | null>(null)
  const abortControllerRef = useRef<AbortController | null>(null)

  // fillHeight 模式：用 ResizeObserver 动态计算 tbody 可用高度
  const measureHeight = useCallback(() => {
    if (!fillHeight || !wrapperRef.current) return
    const wrapper = wrapperRef.current
    const wrapperHeight = wrapper.clientHeight
    // 找到 thead 和 pagination 的高度
    const thead = wrapper.querySelector('.ant-table-thead') as HTMLElement | null
    const pagination = wrapper.querySelector('.ant-pagination') as HTMLElement | null
    const theadH = thead?.offsetHeight ?? 0
    const paginationH = pagination ? pagination.offsetHeight : 0
    setComputedScrollY(wrapperHeight - theadH - paginationH - 2)
  }, [fillHeight])

  useEffect(() => {
    if (!fillHeight || !wrapperRef.current) return
    const ro = new ResizeObserver(measureHeight)
    ro.observe(wrapperRef.current)
    const timer = setTimeout(measureHeight, 100)
    return () => {
      ro.disconnect()
      clearTimeout(timer)
    }
  }, [fillHeight, measureHeight])

  /** Sync initial data when provided without API */
  useEffect(() => {
    if (initialData && !apiUrl) {
      setData(initialData)
    }
  }, [initialData, apiUrl])

  /** Initialize table and load data from first page with debounce */
  const loadData = () => {
    if (!apiUrl) return

    if (debounceTimerRef.current) {
      clearTimeout(debounceTimerRef.current)
    }
    debounceTimerRef.current = setTimeout(() => {
      getList({
        ...currentPagination,
        page: 1
      })
    }, 300)
  }

  /** Fetch data from API with pagination */
  const getList = (pageData: TablePaginationConfig) => {
    if (!apiUrl) {
      return
    }

    if (abortControllerRef.current) {
      abortControllerRef.current.abort()
    }

    const abortController = new AbortController()
    abortControllerRef.current = abortController

    let params = dealSo(apiParams || {})
    if (pagination) {
      setCurrentPagination({
        ...currentPagination,
        ...pageData,
      })
      params = { ...params, ...pageData, [currentPageKey]: pageData.page }
    }
    setLoading(true)
    /** Build query parameters and call API */
    request.get(apiUrl, params, { signal: abortController.signal })
      .then((res: any) => {
        if (abortController.signal.aborted) return
        /** Support two response formats: direct total or total in page object */
        const totalCount = res.page?.total ?? res.total ?? 0;
        setTotal(totalCount)
        setData(Array.isArray(res.items) ? res.items : Array.isArray(res.hosts) ? res.hosts : Array.isArray(res.list) ? res.list : res || [])
        setLoading(false)
        setTimeout(measureHeight, 50)
        onLoad?.(res)
      })
      .catch(err => {
        if (abortController.signal.aborted) return
        if (err.name !== 'AbortError') {
          if (onLoadError) {
            setData([])
            onLoadError(() => getList(pageData))
          } else {
            console.log('err', err)
          }
        }
        setLoading(false)
      })
  }

  /** Reload data when initialized or apiParams changes */
  useEffect(() => {
    loadData()
    return () => {
      if (debounceTimerRef.current) clearTimeout(debounceTimerRef.current)
      abortControllerRef.current?.abort()
    }
  }, [apiParams])

  /** Handle page change event */
  const handlePageChange = (page: number, pagesize: number) => {
    getList({
      page: page,
      pagesize
    })
  }

  /** Pagination configuration with i18n support */
  const paginationConfig = pagination ? ({
    ...(typeof pagination === 'object' ? pagination : {}),
    ...currentPagination,
    current: currentPagination.page,
    pageSize: currentPagination.pagesize,
    total,
    onChange: handlePageChange,
    showSizeChanger: true,
    showQuickJumper: true,
    showTotal: (totalCount: number) => t('table.totalRecords', { total: totalCount })
  }) : false;


  /** Merge partial rows returned by polling into the current page data. */
  const updateRows = useCallback((items: any[]) => {
    if (!Array.isArray(items) || items.length === 0) return;
    const getKey = typeof rowKey === 'function'
      ? (row: T) => String((rowKey as (record: T) => string)(row))
      : (row: T) => String((row as Record<string, unknown>)[rowKey as string]);
    const incoming = new Map(items.map((item) => [
      typeof rowKey === 'function'
        ? String((rowKey as (record: any) => string)(item))
        : String((item as Record<string, unknown>)[rowKey as string]),
      item as T,
    ]));
    setData((previous) => previous.map((row) => incoming.get(getKey(row)) ?? row));
  }, [rowKey]);

  /** Expose loadData and getList methods to parent component via ref */
  useImperativeHandle(ref, () => ({
    loadData,
    getList,
    updateRows,
    total: total,
  }));

  /** Calculate scroll configuration based on props */
  const getScrollConfig = () => {
    if (fillHeight) {
      return { x: 'max-content' as const, y: computedScrollY }
    }
    if (!isScroll && !scrollX && !scrollY) return undefined;

    const config: { x?: number | string | true; y?: number | string } = {};

    /** Only apply horizontal scroll when there is data */
    if (scrollX !== undefined && data.length > 0) {
      config.x = scrollX;
    } else if (isScroll) {
      config.x = 'max-content';
    }

    if (scrollY !== undefined) {
      config.y = scrollY;
    } else if (isScroll) {
      config.y = 'calc(100vh - 224px)';
    }

    return Object.keys(config).length > 0 ? config : undefined;
  };

  const tableNode = (
    <Table<T>
      {...props}
      rowKey={rowKey}
      loading={loading}
      columns={columns}
      dataSource={projectRows ? projectRows(data) : data}
      pagination={paginationConfig}
      rowSelection={rowSelection}
      locale={{ emptyText: <Empty size={emptySize} subTitle={emptyText} /> }}
      scroll={getScrollConfig()}
      tableLayout="auto"
    />
  )

  if (fillHeight) {
    return (
      <Flex vertical ref={wrapperRef} className="rb:h-full">
        {tableNode}
      </Flex>
    )
  }

  return tableNode
}) as <T = Record<string, unknown>, Q = Record<string, unknown>>(props: TableComponentProps<T, Q> & { ref?: React.Ref<TableRef> }) => React.ReactElement;

export default RbTable;
