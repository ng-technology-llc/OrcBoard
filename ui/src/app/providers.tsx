/**
 * 全局状态与网络提供者
 *
 * 配置 TanStack Query 5 QueryClient 与全局选项。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import type { ReactNode } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { BOARD_POLL_INTERVAL_MS, BOARD_QUERY_KEY } from '../api/board';

export function createQueryClient(): QueryClient {
  const client = new QueryClient({
    defaultOptions: {
      queries: {
        refetchOnWindowFocus: true,
        refetchIntervalInBackground: false,
        structuralSharing: true,
        retry: false,
      },
    },
  });
  // 只给看板（/api/board）设 staleTime：看板每 2 秒轮询一次，数据本来就在这个节奏里换。
  // 画面按路由懒加载（#1244）后，画面里的 useBoard 比外壳的晚一步挂上；staleTime 为 0 时它一挂上
  // 就又取一次，首屏会白跑两趟。取一个轮询间隔，迟到的 observer 直接吃同一份数据，首屏只发一次请求。
  // 不能写进全局默认：全局默认会被所有没写 staleTime 的查询继承（例如 CI 队列 ['ci']），
  // 那样回到前台、切回页面时的补拉会因为「数据不足 2 秒」被跳过（B-ci-030/112/114/135）。
  client.setQueryDefaults(BOARD_QUERY_KEY, { staleTime: BOARD_POLL_INTERVAL_MS });
  return client;
}

export const defaultQueryClient = createQueryClient();

export interface ProvidersProps {
  children: ReactNode;
  client?: QueryClient;
}

export function Providers({ children, client = defaultQueryClient }: ProvidersProps) {
  return (
    <QueryClientProvider client={client}>
      {children}
    </QueryClientProvider>
  );
}

export default Providers;
