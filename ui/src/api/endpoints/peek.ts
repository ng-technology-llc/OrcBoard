/**
 * 读终端接口封装
 *
 * 契约定义：docs/contract/schemas/endpoints/peek.schema.json
 * 不变式：没有类型断言（as const 除外）。
 */

import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { getJSON, type RequestOptions } from '../client';
import type { ApiPeek } from '../gen/endpoints/peek';

export interface PeekEndpointParams {
  pane: string;
  screen?: number | boolean | string;
}

export interface UsePeekEndpointOptions {
  enabled?: boolean;
}

export function buildPeekEndpointUrl(params: PeekEndpointParams): string {
  const query = new URLSearchParams();
  query.set('pane', params.pane);
  if (params.screen !== undefined) {
    query.set('screen', String(params.screen));
  }
  return `/api/peek?${query.toString()}`;
}

export async function fetchPeekEndpoint(
  params: PeekEndpointParams,
  options?: RequestOptions,
): Promise<ApiPeek> {
  const url = buildPeekEndpointUrl(params);
  return getJSON<ApiPeek>(url, options);
}

export function usePeekEndpoint(
  params: PeekEndpointParams,
  options?: UsePeekEndpointOptions,
): UseQueryResult<ApiPeek, Error> {
  const isEnabled = Boolean(params.pane) && (options?.enabled ?? true);
  return useQuery({
    queryKey: ['peek', params.pane, params.screen] as const,
    queryFn: ({ signal }) => fetchPeekEndpoint(params, { signal }),
    enabled: isEnabled,
  });
}
