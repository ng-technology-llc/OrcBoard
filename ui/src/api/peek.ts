/**
 * 读终端共用 Hook
 *
 * 统一各处读取终端屏幕与单聊记录的节奏：2 秒、30 秒、按需三种。
 * 请求只经由 endpoints/peek.ts 的封装发出；页面隐藏时停止轮询，恢复可见后继续。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { fetchPeekEndpoint } from './endpoints/peek';
import { useEventsConnected } from './events';
import type { ApiPeek } from './gen/endpoints/peek';

export const PEEK_FAST_INTERVAL_MS = 2000;
export const PEEK_SLOW_INTERVAL_MS = 30000;

/** 读取节奏：2s 每 2 秒一次（连着推送时 30 秒一次），30s 每 30 秒一次，manual 只在挂载和手动刷新时读。 */
export type PeekCadence = '2s' | '30s' | 'manual';

export interface UsePeekOptions {
  screen?: number | boolean | string;
  enabled?: boolean;
}

export function resolvePeekInterval(cadence: PeekCadence, connected = false): number | false {
  switch (cadence) {
    case '2s':
      return connected ? PEEK_SLOW_INTERVAL_MS : PEEK_FAST_INTERVAL_MS;
    case '30s':
      return PEEK_SLOW_INTERVAL_MS;
    case 'manual':
      return false;
  }
}

export function usePeek(
  pane: string,
  cadence: PeekCadence = 'manual',
  options?: UsePeekOptions,
): UseQueryResult<ApiPeek, Error> {
  const connected = useEventsConnected();
  const screen = options?.screen;
  const isEnabled = Boolean(pane) && (options?.enabled ?? true);

  return useQuery({
    queryKey: ['peek', pane, screen] as const,
    queryFn: ({ signal }) => fetchPeekEndpoint({ pane, screen }, { signal }),
    enabled: isEnabled,
    refetchInterval: resolvePeekInterval(cadence, connected),
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
    retry: false,
  });
}
