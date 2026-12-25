/**
 * Skeleton placeholders for model cards and drawer cards while data loads.
 */

import { Flex, Skeleton } from 'antd';

import { plazaCls } from '../plazaStyles';

interface ModelCardSkeletonGridProps {
  count?: number;
  gridClassName?: string;
}

/** Grid of skeleton cards matching the model card layout. */
export const ModelCardSkeletonGrid = ({
  count = 8,
  gridClassName = plazaCls.grid,
}: ModelCardSkeletonGridProps) => (
  <div className={gridClassName} aria-hidden="true">
    {Array.from({ length: count }, (_, index) => (
      <div key={index} className={plazaCls.cardSkeleton}>
        <Skeleton
          active
          title={{ width: '58%' }}
          paragraph={{ rows: 3, width: ['100%', '82%', '64%'] }}
        />
      </div>
    ))}
  </div>
);

interface CardListSkeletonProps {
  count?: number;
}

/** Skeleton cards for drawer connection / model group lists. */
export const CardListSkeleton = ({ count = 2 }: CardListSkeletonProps) => (
  <Flex vertical gap={16} aria-hidden="true">
    {Array.from({ length: count }, (_, index) => (
      <div key={index} className={plazaCls.cardSkeleton}>
        <Skeleton active title={{ width: '45%' }} paragraph={{ rows: 2 }} />
      </div>
    ))}
  </Flex>
);

export default ModelCardSkeletonGrid;
