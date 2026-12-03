/**
 * 工单最新裁定与结论提取接口
 *
 * 契约定义：docs/contract/schemas/endpoints/conclusion.schema.json
 * 不变式：没有类型断言（as const 除外）。
 */

import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { getJSON, type RequestOptions } from '../client';
import type { ApiConclusion } from '../gen/endpoints/conclusion';

export interface ConclusionParams {
  repo: string;
  n: number | string;
}

export interface UseConclusionOptions {
  enabled?: boolean;
}

export function buildConclusionUrl(params: ConclusionParams): string {
  const query = new URLSearchParams();
  query.set('repo', params.repo);
  query.set('n', String(params.n));
  return `/api/conclusion?${query.toString()}`;
}

export async function fetchConclusion(
  params: ConclusionParams,
  options?: RequestOptions,
): Promise<ApiConclusion> {
  const url = buildConclusionUrl(params);
  return getJSON<ApiConclusion>(url, options);
}

export function useConclusion(
  params: ConclusionParams,
  options?: UseConclusionOptions,
): UseQueryResult<ApiConclusion, Error> {
  const isEnabled = Boolean(params.repo) && Boolean(params.n) && (options?.enabled ?? true);
  return useQuery({
    queryKey: ['conclusion', params.repo, String(params.n)] as const,
    queryFn: ({ signal }) => fetchConclusion(params, { signal }),
    enabled: isEnabled,
  });
}
