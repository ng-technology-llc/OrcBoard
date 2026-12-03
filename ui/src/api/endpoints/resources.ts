/**
 * 存储清理与磁盘占用统计接口
 *
 * 契约定义：docs/contract/schemas/endpoints/resources.schema.json
 * 不变式：没有类型断言（as const 除外）。
 */

import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { getJSON, type RequestOptions } from '../client';
import type { ApiResources } from '../gen/endpoints/resources';

export interface UseResourcesOptions {
  enabled?: boolean;
}

export async function fetchResources(options?: RequestOptions): Promise<ApiResources> {
  return getJSON<ApiResources>('/api/resources', options);
}

export function useResources(options?: UseResourcesOptions): UseQueryResult<ApiResources, Error> {
  return useQuery({
    queryKey: ['resources'] as const,
    queryFn: ({ signal }) => fetchResources({ signal }),
    enabled: options?.enabled,
  });
}
