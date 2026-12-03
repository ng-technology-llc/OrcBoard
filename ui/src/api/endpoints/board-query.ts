/**
 * 看板查询参数封装
 *
 * 契约定义：docs/contract/schemas/endpoints/board-query.schema.json
 * 不变式：没有类型断言（as const 除外）。
 */

import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { getJSON, type RequestOptions } from '../client';
import type { ApiBoard } from '../gen/endpoints/board-query';
import type { Board } from '../types';
import { handleUiVersion } from '../version';

export interface UseBoardQueryOptions {
  enabled?: boolean;
}

export function buildBoardQueryUrl(params?: ApiBoard): string {
  if (!params?.since) {
    return '/api/board';
  }
  const query = new URLSearchParams();
  query.set('since', params.since);
  return `/api/board?${query.toString()}`;
}

export async function fetchBoardQuery(
  params?: ApiBoard,
  options?: RequestOptions,
): Promise<Board> {
  const url = buildBoardQueryUrl(params);
  const data = await getJSON<Board>(url, options);
  if (data.ui_version) {
    handleUiVersion(data.ui_version);
  }
  return data;
}

export function useBoardQuery(
  params?: ApiBoard,
  options?: UseBoardQueryOptions,
): UseQueryResult<Board, Error> {
  return useQuery({
    queryKey: ['board-query', params?.since] as const,
    queryFn: ({ signal }) => fetchBoardQuery(params, { signal }),
    enabled: options?.enabled,
  });
}
