/**
 * 模型用量快照与手动刷新接口
 *
 * 契约定义：docs/contract/schemas/endpoints/usage.schema.json（GET）与 actions/usage-refresh.schema.json（POST）
 * 不变式：没有类型断言（as const 除外）。
 */

import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationOptions,
  type UseMutationResult,
  type UseQueryResult,
} from '@tanstack/react-query';
import { getJSON, postJSON, type RequestOptions } from '../client';
import type { ApiUsageRefresh } from '../gen/actions/usage-refresh';
import type { ApiUsage } from '../gen/endpoints/usage';

export const USAGE_QUERY_KEY = ['usage'] as const;

export interface UseUsageOptions {
  enabled?: boolean;
  refetchInterval?: number | false;
}

export async function fetchUsage(options?: RequestOptions): Promise<ApiUsage> {
  return getJSON<ApiUsage>('/api/usage', options);
}

export function useUsage(options?: UseUsageOptions): UseQueryResult<ApiUsage, Error> {
  return useQuery({
    queryKey: USAGE_QUERY_KEY,
    queryFn: ({ signal }) => fetchUsage({ signal }),
    enabled: options?.enabled,
    refetchInterval: options?.refetchInterval,
  });
}

export async function refreshUsage(options?: RequestOptions): Promise<ApiUsageRefresh> {
  return postJSON<ApiUsageRefresh>('/api/usage/refresh', {}, options);
}

export function useRefreshUsage(
  options?: UseMutationOptions<ApiUsageRefresh, Error, void>,
): UseMutationResult<ApiUsageRefresh, Error, void> {
  const queryClient = useQueryClient();

  return useMutation({
    ...options,
    mutationFn: () => refreshUsage(),
    onSuccess: (data, variables, onMutateResult, context) => {
      queryClient.setQueryData<ApiUsage>(USAGE_QUERY_KEY, data.usage);
      return options?.onSuccess?.(data, variables, onMutateResult, context);
    },
  });
}
