/**
 * 角色模型快照与并发工人数限制接口
 *
 * 契约定义：docs/contract/schemas/endpoints/roles.schema.json
 * 不变式：没有类型断言（as const 除外）。
 */

import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { getJSON, type RequestOptions } from '../client';
import type { ApiRoles } from '../gen/endpoints/roles';

export interface UseRolesOptions {
  enabled?: boolean;
}

export async function fetchRoles(options?: RequestOptions): Promise<ApiRoles> {
  return getJSON<ApiRoles>('/api/roles', options);
}

export function useRoles(options?: UseRolesOptions): UseQueryResult<ApiRoles, Error> {
  return useQuery({
    queryKey: ['roles'] as const,
    queryFn: ({ signal }) => fetchRoles({ signal }),
    enabled: options?.enabled,
  });
}
