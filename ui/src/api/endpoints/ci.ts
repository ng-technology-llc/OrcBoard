/**
 * CI 队列接口
 *
 * 契约定义：docs/contract/schemas/endpoints/ci.schema.json
 * 不变式：没有类型断言（as const 除外）。
 */

import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { getJSON, type RequestOptions } from '../client';
import type { ApiCi } from '../gen/endpoints/ci';

export interface UseCiOptions {
  enabled?: boolean;
  refetchInterval?: number | false;
}

export async function fetchCi(options?: RequestOptions): Promise<ApiCi> {
  return getJSON<ApiCi>('/api/ci', options);
}

export function useCi(options?: UseCiOptions): UseQueryResult<ApiCi, Error> {
  return useQuery({
    queryKey: ['ci'] as const,
    queryFn: ({ signal }) => fetchCi({ signal }),
    enabled: options?.enabled,
    refetchInterval: options?.refetchInterval,
  });
}
