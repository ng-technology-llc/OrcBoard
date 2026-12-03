/**
 * 看板数据接口与轮询 Hook
 *
 * 规范：推送连着时由 board 事件按指纹决定重取（events.ts），30 秒轮询备用；推送未连上时每 2 秒拉一次 /api/board，超时 10 秒；
 * 页面隐藏时停（不留定时器），回到前台立即拉一次；
 * 用结构共享，没变的子对象引用不变；连续 2 次失败对外报「断线」，下一次成功恢复。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { useSyncExternalStore } from 'react';
import { useQuery } from '@tanstack/react-query';
import { getJSON, type RequestOptions } from './client';
import { useEventsConnected } from './events';
import type { Board } from './types';
import { handleUiVersion } from './version';

export const BOARD_QUERY_KEY = ['board'] as const;
export const BOARD_POLL_INTERVAL_MS = 2000;
export const BOARD_SLOW_INTERVAL_MS = 30000;
export const BOARD_TIMEOUT_MS = 10000;
export const BOARD_LOST_POLLS = 2;

let consecutiveFailures = 0;

export function getConsecutiveFailures(): number {
  return consecutiveFailures;
}

export function isBoardDisconnected(): boolean {
  return consecutiveFailures >= BOARD_LOST_POLLS;
}

export function resetConsecutiveFailuresForTesting(): void {
  consecutiveFailures = 0;
}

export interface BoardFetchOptions extends RequestOptions {
  /** 完成记录回溯到的时刻（epoch 秒）；不传时后台只给最近一天（#1499）。 */
  since?: number;
}

export async function fetchBoard(options?: BoardFetchOptions): Promise<Board> {
  const url = options?.since === undefined ? '/api/board' : `/api/board?since=${Math.floor(options.since)}`;
  try {
    const data = await getJSON<Board>(url, {
      timeoutMs: BOARD_TIMEOUT_MS,
      signal: options?.signal,
      headers: options?.headers,
    });
    consecutiveFailures = 0;
    if (data.ui_version) {
      handleUiVersion(data.ui_version);
    }
    return data;
  } catch (err) {
    consecutiveFailures += 1;
    throw err;
  }
}

export interface UseBoardOptions {
  enabled?: boolean;
  initialData?: Board;
  /** 完成记录回溯到的时刻（epoch 秒）。带上它的请求单独成一个查询，不和默认看板共用（#1499）。 */
  since?: number;
}

export interface UseBoardResult {
  data: Board | undefined;
  isLoading: boolean;
  error: Error | null;
  isDisconnected: boolean;
  disconnected: boolean;
  consecutiveFailures: number;
  refetch: () => Promise<unknown>;
}

function subscribeVisibility(onChange: () => void): () => void {
  document.addEventListener('visibilitychange', onChange);
  return () => document.removeEventListener('visibilitychange', onChange);
}

/** 看板和简报的轮询间隔：推送连着 30 秒，未连上 2 秒；页面在后台时不轮询，也不留定时器 */
export function useBoardPollInterval(): number | false {
  const connected = useEventsConnected();
  const hidden = useSyncExternalStore(subscribeVisibility, () => document.visibilityState === 'hidden', () => false);
  if (hidden) return false;
  return connected ? BOARD_SLOW_INTERVAL_MS : BOARD_POLL_INTERVAL_MS;
}

export function useBoard(options?: UseBoardOptions): UseBoardResult {
  const refetchInterval = useBoardPollInterval();
  const since = options?.since;
  const query = useQuery({
    queryKey: since === undefined ? BOARD_QUERY_KEY : [...BOARD_QUERY_KEY, 'since', since],
    // 不把 TanStack 的 signal 传下去：StrictMode 下首次挂载会被卸载再挂回来，第一次挂载的那次
    // 拉取随之中止，第二次挂载只好再发一次，首屏就成了两次（#1245，开发模式下多出来的是被取消的那次）。
    // 看板请求自己带 10 秒超时（BOARD_TIMEOUT_MS），照 useRolesPoll.ts 的做法不传 signal。
    queryFn: () => fetchBoard({ since }),
    refetchInterval,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
    // 首屏只拉一次：看板数据每 2 秒都在轮询，所以它一直是「陈旧」状态，默认的 refetchOnMount 会让
    // 数据到了以后才挂上的观察者（项目页各块在拿到项目之后才渲染）再补拉一次，首屏就成了两次。
    // 后续刷新仍由 2 秒轮询和回到前台时的 refetchOnWindowFocus 负责，间隔和行为都不变。
    refetchOnMount: false,
    retry: false,
    structuralSharing: true,
    placeholderData: (previousData) => previousData,
    enabled: options?.enabled,
    initialData: options?.initialData,
  });

  const isDisconnected = consecutiveFailures >= BOARD_LOST_POLLS;

  return {
    data: query.data,
    isLoading: query.isLoading,
    error: query.error instanceof Error ? query.error : null,
    isDisconnected,
    disconnected: isDisconnected,
    consecutiveFailures,
    refetch: query.refetch,
  };
}
