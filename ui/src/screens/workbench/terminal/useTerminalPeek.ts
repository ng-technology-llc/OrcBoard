import { useState, useEffect, useRef } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { fetchPeekEndpoint } from '../../../api/endpoints/peek';
import type { ApiPeek } from '../../../api/gen/endpoints/peek';

export const TERMINAL_FAST_INTERVAL_MS = 2000;
export const TERMINAL_SLOW_INTERVAL_MS = 30000;
export const TERMINAL_SECOND_PULL_DELAY_MS = 6000;

export interface UseTerminalPeekOptions {
  enabled?: boolean;
  replyArrived?: boolean;
  /**
   * 你最近一句话的时刻（看板 last_exchange.you.at）。同一窗格上它变了，就是又发出了一句话：
   * 6 秒后再读一次历史对话，领队的后续回复才不会等到下一轮慢读。首次出现的值（冷启动、切换窗格）不算发话。
   */
  sentAt?: string;
}

export interface UseTerminalPeekResult {
  data: ApiPeek | undefined;
  isLoading: boolean;
  isWorking: boolean;
  isStreamDone: boolean;
  liveText: string;
}

export function useTerminalPeek(
  pane: string,
  status: string,
  options?: UseTerminalPeekOptions,
): UseTerminalPeekResult {
  const isWorking = status === 'working';
  const isEnabled = Boolean(pane) && (options?.enabled ?? true);
  const queryClient = useQueryClient();

  const [streamDoneByRead, setIsStreamDone] = useState<boolean>(false);
  // 看板里领队已有回复，或者读屏幕时读到了回复，都算本轮结束。回复在看板里一出现（含冷启动）
  // 当次渲染就不读屏幕，不等下面的副作用把状态改过来，否则会多读一次屏幕。
  const isStreamDone = streamDoneByRead || Boolean(options?.replyArrived);
  const lastSentRef = useRef<{ pane: string; at: string | undefined } | null>(null);

  // 一轮回复到了就停止读屏幕；下一轮开始（还没有回复）就重新读屏幕
  useEffect(() => {
    setIsStreamDone(Boolean(options?.replyArrived));
  }, [options?.replyArrived]);

  useEffect(() => {
    if (!isWorking) {
      setIsStreamDone(false);
    }
  }, [isWorking]);

  const shouldPollScreen = isWorking && !isStreamDone;
  const pollInterval = shouldPollScreen
    ? TERMINAL_FAST_INTERVAL_MS
    : TERMINAL_SLOW_INTERVAL_MS;

  const screenParam: number | undefined = shouldPollScreen ? undefined : 0;

  const queryKey = ['terminal-peek', pane, screenParam] as const;

  // 记下本轮开始的时刻：缓存里上一轮留下的屏幕读取结果比它更早，不能用来判定本轮结束。
  // 本轮开始有两种：领队从空闲变工作；领队一直在工作、上一轮回复已到后用户再次发话（replyArrived 由 true 变回 false）。
  const roundStartedAtRef = useRef<number>(0);
  useEffect(() => {
    if (isWorking && !options?.replyArrived) {
      roundStartedAtRef.current = Date.now();
    }
  }, [isWorking, options?.replyArrived]);

  const { data, dataUpdatedAt, isLoading } = useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      fetchPeekEndpoint(
        {
          pane,
          ...(screenParam !== undefined ? { screen: screenParam } : {}),
        },
        { signal },
      ),
    enabled: isEnabled,
    refetchInterval: isEnabled ? pollInterval : false,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
    retry: false,
  });

  // 只在正在读屏幕、且结果是本轮开始之后取到的，才用它里面的回复判定本轮结束；
  // 读历史时手里的回复可能是上一轮的，缓存里的屏幕结果也可能是上一轮的，都不能拿来判定新一轮。
  useEffect(() => {
    if (!shouldPollScreen || !data?.reply) return;
    if (dataUpdatedAt < roundStartedAtRef.current) return;
    setIsStreamDone(true);
  }, [shouldPollScreen, data?.reply, dataUpdatedAt]);

  // 发话后的第二次读取：读的是历史对话（screen=0），结果写进同一把键，界面和后续读取都用得上。
  const sentAt = options?.sentAt;
  useEffect(() => {
    const prev = lastSentRef.current;
    lastSentRef.current = { pane, at: sentAt };
    if (!pane || !sentAt || !prev || prev.pane !== pane || prev.at === sentAt) return;
    const timer = setTimeout(() => {
      void queryClient.fetchQuery({
        queryKey: ['terminal-peek', pane, 0] as const,
        queryFn: ({ signal }) => fetchPeekEndpoint({ pane, screen: 0 }, { signal }),
        staleTime: 0,
      });
    }, TERMINAL_SECOND_PULL_DELAY_MS);
    return () => clearTimeout(timer);
  }, [pane, sentAt, queryClient]);

  const liveText = shouldPollScreen && data?.text ? data.text : '';

  return {
    data,
    isLoading,
    isWorking,
    isStreamDone,
    liveText,
  };
}
