/**
 * 历史提问与回答明细接口
 *
 * 契约定义：docs/contract/schemas/endpoints/asks.schema.json
 * 不变式：没有类型断言（as const 除外）。
 */

import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { getJSON, type RequestOptions } from '../client';
import type { ApiAsks } from '../gen/endpoints/asks';

export interface AsksParams {
  panes?: string | string[];
  q?: string;
}

export interface UseAsksOptions {
  enabled?: boolean;
}

export function buildAsksUrl(params?: AsksParams): string {
  if (!params) {
    return '/api/asks';
  }
  const query = new URLSearchParams();
  if (params.panes !== undefined) {
    const panesStr = Array.isArray(params.panes) ? params.panes.join(',') : params.panes;
    query.set('panes', panesStr);
  }
  if (params.q !== undefined && params.q !== '') {
    query.set('q', params.q);
  }
  const queryString = query.toString();
  return queryString ? `/api/asks?${queryString}` : '/api/asks';
}

export async function fetchAsks(
  params?: AsksParams,
  options?: RequestOptions,
): Promise<ApiAsks> {
  const url = buildAsksUrl(params);
  return getJSON<ApiAsks>(url, options);
}

export function useAsks(
  params?: AsksParams,
  options?: UseAsksOptions,
): UseQueryResult<ApiAsks, Error> {
  return useQuery({
    queryKey: ['asks', params?.panes, params?.q] as const,
    queryFn: ({ signal }) => fetchAsks(params, { signal }),
    enabled: options?.enabled,
  });
}
