/**
 * 回复与屏幕内容 AI 概括接口
 *
 * 契约定义：docs/contract/schemas/endpoints/reply-summary.schema.json
 * 不变式：没有类型断言（as const 除外）。
 */

import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { getJSON, type RequestOptions } from '../client';
import type { ApiReplySummary } from '../gen/endpoints/reply-summary';

export interface ReplySummaryParams {
  pane: string;
}

export interface UseReplySummaryOptions {
  enabled?: boolean;
}

export function buildReplySummaryUrl(params: ReplySummaryParams): string {
  const query = new URLSearchParams();
  query.set('pane', params.pane);
  return `/api/reply-summary?${query.toString()}`;
}

export async function fetchReplySummary(
  params: ReplySummaryParams,
  options?: RequestOptions,
): Promise<ApiReplySummary> {
  const url = buildReplySummaryUrl(params);
  return getJSON<ApiReplySummary>(url, options);
}

export function useReplySummary(
  params: ReplySummaryParams,
  options?: UseReplySummaryOptions,
): UseQueryResult<ApiReplySummary, Error> {
  const isEnabled = Boolean(params.pane) && (options?.enabled ?? true);
  return useQuery({
    queryKey: ['reply-summary', params.pane] as const,
    queryFn: ({ signal }) => fetchReplySummary(params, { signal }),
    enabled: isEnabled,
  });
}
