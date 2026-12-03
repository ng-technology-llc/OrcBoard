/**
 * 工单摘要与复选框勾选状态接口
 *
 * 契约定义：docs/contract/schemas/endpoints/issue.schema.json
 * 不变式：没有类型断言（as const 除外）。
 */

import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { getJSON, type RequestOptions } from '../client';
import type { ApiIssue } from '../gen/endpoints/issue';

export interface IssueParams {
  repo: string;
  n: number | string;
}

export interface UseIssueOptions {
  enabled?: boolean;
}

export function buildIssueUrl(params: IssueParams): string {
  const query = new URLSearchParams();
  query.set('repo', params.repo);
  query.set('n', String(params.n));
  return `/api/issue?${query.toString()}`;
}

export async function fetchIssue(
  params: IssueParams,
  options?: RequestOptions,
): Promise<ApiIssue> {
  const url = buildIssueUrl(params);
  return getJSON<ApiIssue>(url, options);
}

export function useIssue(
  params: IssueParams,
  options?: UseIssueOptions,
): UseQueryResult<ApiIssue, Error> {
  const isEnabled = Boolean(params.repo) && Boolean(params.n) && (options?.enabled ?? true);
  return useQuery({
    queryKey: ['issue', params.repo, String(params.n)] as const,
    queryFn: ({ signal }) => fetchIssue(params, { signal }),
    enabled: isEnabled,
  });
}
