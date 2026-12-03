/**
 * Owner 简报接口
 *
 * 契约定义：docs/contract/schemas/endpoints/catchup.schema.json
 * 不变式：没有类型断言（as const 除外）。
 */

import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { getJSON, postJSON, type RequestOptions } from '../client';
import { useBoardPollInterval } from '../board';
import type { ApiCatchup } from '../gen/endpoints/catchup';

export interface FetchCatchupOptions extends RequestOptions {
  all?: boolean;
}

export interface UseCatchupOptions {
  all?: boolean;
  enabled?: boolean;
  refetchInterval?: number | false;
}

export interface CatchupShownParams {
  keys: string[];
  via?: 'board' | 'chat';
}

export interface CatchupShownResult {
  ok: boolean;
  marked: number;
}

export async function fetchCatchup(options?: FetchCatchupOptions): Promise<ApiCatchup> {
  const url = options?.all ? '/api/catchup?all=1' : '/api/catchup';
  return getJSON<ApiCatchup>(url, options);
}

export function useCatchup(options?: UseCatchupOptions): UseQueryResult<ApiCatchup, Error> {
  const all = options?.all === true;
  // 推送连着时由 board 事件的 catchup_sig 决定重取（events.ts），轮询只防推送丢事件
  const pollInterval = useBoardPollInterval();
  return useQuery({
    queryKey: all ? (['catchup', 'all'] as const) : (['catchup'] as const),
    queryFn: ({ signal }) => fetchCatchup({ all, signal }),
    enabled: options?.enabled,
    refetchInterval: pollInterval === false ? false : (options?.refetchInterval ?? pollInterval),
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
    retry: false,
    structuralSharing: true,
    placeholderData: (previousData) => previousData,
  });
}

export async function postCatchupShown(
  params: CatchupShownParams,
  options?: RequestOptions,
): Promise<CatchupShownResult> {
  return postJSON<CatchupShownResult>(
    '/api/catchup/shown',
    { keys: params.keys, via: params.via ?? 'board' },
    options,
  );
}
