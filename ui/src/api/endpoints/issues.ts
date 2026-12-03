/**
 * 全部项目工单列表接口
 *
 * 契约定义：docs/contract/schemas/endpoints/issues.schema.json
 * 不变式：没有类型断言（as const 除外）。
 */

import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { getJSON, type RequestOptions } from '../client';
import type { ApiIssues } from '../gen/endpoints/issues';

export interface UseIssuesOptions {
  enabled?: boolean;
}

export async function fetchIssues(options?: RequestOptions): Promise<ApiIssues> {
  return getJSON<ApiIssues>('/api/issues', options);
}

export function useIssues(options?: UseIssuesOptions): UseQueryResult<ApiIssues, Error> {
  return useQuery({
    queryKey: ['issues'] as const,
    queryFn: ({ signal }) => fetchIssues({ signal }),
    enabled: options?.enabled,
  });
}
