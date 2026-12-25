/**
 * PageScrollList Component
 * 
 * An infinite scroll list component with pagination support that:
 * - Automatically loads more data when scrolling to bottom
 * - Supports grid layout with configurable columns
 * - Handles loading and empty states
 * - Exposes refresh method via ref
 * 
 * @component
 */

import React, { useEffect, useState, useRef, useId, forwardRef, useImperativeHandle } from 'react';
import { Row, Col, Skeleton } from 'antd';
import InfiniteScroll from 'react-infinite-scroll-component';

import { request } from '@/utils/request';
import PageEmpty from '@/components/Empty/PageEmpty'

/** Default page size for pagination */
const PAGE_SIZE = 20;

/** Ignore pagination briefly after container size changes (e.g. toggling DevTools) */
const RESIZE_GUARD_MS = 300;

/** Stop auto-filling after this many consecutive extra pages */
const MAX_AUTO_FILL_PAGES = 10;

/** API response structure with pagination metadata */
interface ApiResponse<T> {
  items?: T[];
  [key: string]: unknown;
  page: {
    page: number;
    pagesize: number;
    total: number;
    hasnext: boolean;
    has_next?: boolean;
  };
}

/** Ref methods exposed to parent component */
export interface PageScrollListRef {
  refresh: () => void;
  total: number;
}

/** Props interface for PageScrollList component */
interface PageScrollListProps<T, Q = Record<string, unknown>> {
  /** API endpoint URL */
  url: string;
  /** HTTP method; GET sends query params, POST sends a JSON body. */
  method?: 'get' | 'post';
  /** Function to render each list item */
  renderItem?: (item: T, index: number) => React.ReactNode;
  /** Optional renderer that receives all currently loaded items */
  renderItems?: (items: T[]) => React.ReactNode;
  /** Response field containing list items; defaults to items. */
  itemsKey?: string;
  header?: React.ReactNode;
  /** Query parameters for API request */
  query?: Q;
  /** Number of columns in grid layout */
  column?: number;
  /** Additional CSS classes */
  className?: string;
  needLoading?: boolean;
  pageLoading?: React.ReactNode;
  heightClass?: string;
  gutter?: [number, number] | number;
  onTotalChange?: (total: number) => void;
  empty?: React.ReactNode;
  onLoad?: (res: any) => void;
  onError?: () => void;
  onLoadingChange?: (loading: boolean) => void;
  /** Notify parent whenever the accumulated list data changes. */
  onItemsChange?: (items: T[]) => void;
}

const defaultHeightClass = 'rb:h-[calc(100vh-118px)]!';

/** Infinite scroll list component with pagination support */
const PageScrollList = forwardRef(<T, Q = Record<string, unknown>>({
  renderItem,
  renderItems,
  itemsKey = 'items',
  header,
  query,
  url,
  method = 'get',
  column = 4,
  className = '',
  pageLoading,
  needLoading = true,
  heightClass,
  gutter = [12, 12],
  onTotalChange,
  empty,
  onLoad,
  onError,
  onLoadingChange,
  onItemsChange,
}: PageScrollListProps<T, Q>, ref: React.Ref<PageScrollListRef>) => {
  const scrollableTargetId = `page-scroll-list-${useId().replace(/:/g, '')}`;
  /** Expose refresh method to parent component */
  useImperativeHandle(ref, () => ({
    refresh: () => {
      pageRef.current = 1;
      loadingRef.current = false;
      hasMoreRef.current = true;
      setHasMore(true);
      setData([]);
      loadMoreData(true);
    },
    total,
  }));
  const [loading, setLoading] = useState(true);
  const [data, setData] = useState<T[]>([]);
  const [hasMore, setHasMore] = useState(true);
  const scrollRef = useRef<HTMLDivElement>(null);
  const pageRef = useRef(1);
  const requestVersionRef = useRef(0);
  const loadingRef = useRef(false);
  const hasMoreRef = useRef(true);
  const lastResizeAtRef = useRef(0);
  const sizeRef = useRef({ width: 0, height: 0 });
  const autoFillTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const autoFillCountRef = useRef(0);
  const [total, setTotal] = useState(0);
  const onLoadRef = useRef(onLoad);
  const onItemsChangeRef = useRef(onItemsChange);
  const isResizing = () => Date.now() - lastResizeAtRef.current < RESIZE_GUARD_MS;

  useEffect(() => {
    onLoadRef.current = onLoad;
  }, [onLoad]);

  useEffect(() => {
    onItemsChangeRef.current = onItemsChange;
  }, [onItemsChange]);

  useEffect(() => {
    onItemsChangeRef.current?.(data);
  }, [data]);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return;

    sizeRef.current = { width: el.clientWidth, height: el.clientHeight };

    const resizeObserver = new ResizeObserver(() => {
      const nextSize = { width: el.clientWidth, height: el.clientHeight };
      if (
        nextSize.width === sizeRef.current.width &&
        nextSize.height === sizeRef.current.height
      ) {
        return;
      }

      sizeRef.current = nextSize;
      lastResizeAtRef.current = Date.now();

      if (autoFillTimerRef.current) {
        clearTimeout(autoFillTimerRef.current);
        autoFillTimerRef.current = null;
      }
    });

    resizeObserver.observe(el);

    return () => {
      resizeObserver.disconnect();
      if (autoFillTimerRef.current) {
        clearTimeout(autoFillTimerRef.current);
        autoFillTimerRef.current = null;
      }
    };
  }, []);

  /** Load more data from API with pagination */
  const loadMoreData = (reset?: boolean, autoFill = false) => {
    if (loadingRef.current || (!reset && !hasMoreRef.current)) return;
    if (!reset && isResizing()) return;

    if (reset || !autoFill) {
      autoFillCountRef.current = 0;
    } else if (autoFillCountRef.current >= MAX_AUTO_FILL_PAGES) {
      return;
    }
    if (autoFill) autoFillCountRef.current += 1;

    const el = scrollRef.current;
    const startSize = el
      ? { width: el.clientWidth, height: el.clientHeight }
      : null;
    const requestVersion = ++requestVersionRef.current;
    loadingRef.current = true;
    setLoading(true);
    onLoadingChange?.(true);
    const currentPage = reset ? 1 : pageRef.current;
    request[method](url, {
      page: currentPage,
      pagesize: PAGE_SIZE,
      ...(query || {}),
    })
      .then((res) => {
        if (requestVersion !== requestVersionRef.current) return;
        const response = res as ApiResponse<T>;
        const items = response[itemsKey];
        const results = Array.isArray(items) ? items as T[] : Array.isArray(response) ? response as T[] : [];
        const hasNext = Boolean(response.page?.has_next || response.page?.hasnext);
        const nextHasMore = results.length > 0 && hasNext;
        pageRef.current = response.page.page + 1;
        setData(prev => reset ? results : [...prev, ...results]);
        hasMoreRef.current = nextHasMore;
        setHasMore(nextHasMore);
        const newTotal = response.page?.total || 0;
        setTotal(newTotal);
        onTotalChange?.(newTotal);
        onLoadRef.current?.(res)
      })
      .catch(() => {
        if (requestVersion !== requestVersionRef.current) return;
        hasMoreRef.current = false;
        setHasMore(false);
        onError?.();
      })
      .finally(() => {
        if (requestVersion !== requestVersionRef.current) return;
        loadingRef.current = false;
        setLoading(false);
        onLoadingChange?.(false);

        if (autoFillTimerRef.current) {
          clearTimeout(autoFillTimerRef.current);
        }

        // 内容不足以填满容器时，主动继续加载；容器尺寸刚变化时不补页，避免 F12 误触发
        autoFillTimerRef.current = setTimeout(() => {
          autoFillTimerRef.current = null;

          if (requestVersion !== requestVersionRef.current) return;
          if (isResizing()) return;

          const el = scrollRef.current;
          if (!el || !hasMoreRef.current) return;

          const currentSize = {
            width: el.clientWidth,
            height: el.clientHeight,
          };
          if (
            startSize &&
            (currentSize.width !== startSize.width ||
              currentSize.height !== startSize.height)
          ) {
            return;
          }

          if (el.scrollHeight <= el.clientHeight) {
            loadMoreData(false, true);
          }
        }, 0);
      });
  };

  /** Reset and reload when query parameters change */
  const queryKey = JSON.stringify(query);
  useEffect(() => {
    pageRef.current = 1;
    loadingRef.current = false;
    hasMoreRef.current = true;
    setHasMore(true);
    setData([]);
    loadMoreData(true);
    return () => {
      requestVersionRef.current += 1;
      if (autoFillTimerRef.current) {
        clearTimeout(autoFillTimerRef.current);
        autoFillTimerRef.current = null;
      }
    };
  }, [queryKey, url, method, itemsKey]);

  return (
    <div
      ref={scrollRef}
      id={scrollableTargetId}
      className={`rb:overflow-y-auto rb:overflow-x-hidden rb:min-h-0! ${heightClass || defaultHeightClass} ${className}`}
    >
      {header}
      {data.length === 0 && !loading ? (
        empty || <PageEmpty className="rb:h-full!" />
      ) : (
        <InfiniteScroll
          dataLength={data.length}
          next={() => loadMoreData()}
          hasMore={hasMore}
          loader={loading && needLoading ? pageLoading || <Skeleton active className={heightClass || defaultHeightClass} /> : false}
          // endMessage={<Divider plain>It is all, nothing more 🤐</Divider>}
          scrollThreshold={0.9}
          scrollableTarget={scrollableTargetId}
          style={{ overflow: 'visible', width: '100%' }}
        >
          {/* Render grid list */}
          {data.length > 0 ? (
            renderItems
            ? renderItems(data)
            : (
              <Row gutter={gutter}>
                {data.map((item, index) => (
                  <Col key={(item as any).id || index} span={24/column}>
                    {renderItem?.(item, index)}
                  </Col>
                ))}
              </Row>
            )
          ) : null}
        </InfiniteScroll>
      )}
    </div>
  );
}) as <T = Record<string, unknown>, Q = Record<string, unknown>>(props: PageScrollListProps<T, Q> & { ref?: React.Ref<PageScrollListRef> }) => React.ReactElement;

export default PageScrollList;