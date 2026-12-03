/**
 * CI 队列的读取节奏（docs/design/ci-queue.md「刷新和断线」）
 * - 还没有任何一轮数据：4 秒后再读（FIRST_POLL_MS）；
 * - 有数据：30 秒一次；数据本身超过 30 秒（且不是读取失败、不是限额）：4 秒后再读，最多连续 4 次；
 * - 页面不可见时 react-query 不拉（refetchIntervalInBackground 为 false），回到前台由它立刻拉（B-ci-114，不看上次读取多久以前）；
 * - 从看板别的页切回本页（重新挂载）：上次读取超过 30 秒，或手头数据本身超过 30 秒（本来就要补拉）才立刻读（B-ci-030，#1919）。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useEffect, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { fetchCi } from '../../api/endpoints/ci';
import type { ApiCi } from '../../api/gen/endpoints/ci';
import { CATCHUP_MS, CATCHUP_TRIES, FIRST_POLL_MS, POLL_MS } from './model';

/** 下一次读取的间隔（毫秒）；false 表示不再自动读取 */
export function pollDelayMs(data: ApiCi | undefined, nowMs: number, tries: number): number {
  if (!data || data.checked_at === null || data.checked_at === undefined) return FIRST_POLL_MS;
  const ageMs = nowMs - data.checked_at * 1000;
  const canCatchUp = !data.stale && !data.limited_until;
  if (ageMs > POLL_MS && canCatchUp && tries < CATCHUP_TRIES) return CATCHUP_MS;
  return POLL_MS;
}

/** 切回本页时这份数据还算不算新（react-query 的 staleTime，毫秒）：数据本身超过 POLL_MS 就当已旧，否则按上次读取后 POLL_MS 内不重读 */
export function staleTimeMs(data: ApiCi | undefined, nowMs: number): number {
  if (!data || data.checked_at === null || data.checked_at === undefined) return 0;
  return nowMs - data.checked_at * 1000 > POLL_MS ? 0 : POLL_MS;
}

/** 收到一轮数据后，连续补拉的次数：数据新了就清零，仍旧就加一 */
export function nextCatchUpTries(data: ApiCi | undefined, nowMs: number, tries: number): number {
  if (!data || data.checked_at === null || data.checked_at === undefined) return 0;
  const ageMs = nowMs - data.checked_at * 1000;
  if (ageMs <= POLL_MS) return 0;
  if (data.stale || data.limited_until) return tries;
  return tries + 1;
}

export interface CiPoll {
  data: ApiCi | undefined;
  error: Error | null;
  /** 最近一次成功读取到数据的时刻（毫秒） */
  dataUpdatedAt: number;
  /** 当前时刻（毫秒），每秒刷新一次，页面上的秒数靠它走 */
  nowMs: number;
}

export function useCiPoll(enabled = true): CiPoll {
  const [nowMs, setNowMs] = useState(() => Date.now());
  const triesRef = useRef(0);

  useEffect(() => {
    const timer = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);

  const query = useQuery({
    queryKey: ['ci'] as const,
    queryFn: ({ signal }) => fetchCi({ signal }),
    enabled,
    retry: false,
    refetchIntervalInBackground: false,
    staleTime: (q) => staleTimeMs(q.state.data, Date.now()),
    // 设了 staleTime 以后回到前台也只在数据旧了才拉；设计要回到前台就立刻读，所以写 'always'
    refetchOnWindowFocus: 'always',
    refetchInterval: (q) => pollDelayMs(q.state.data, Date.now(), triesRef.current),
  });

  const data = query.data;
  const dataUpdatedAt = query.dataUpdatedAt;
  useEffect(() => {
    triesRef.current = nextCatchUpTries(data, Date.now(), triesRef.current);
  }, [data, dataUpdatedAt]);

  return {
    data,
    error: query.error instanceof Error ? query.error : null,
    dataUpdatedAt,
    nowMs,
  };
}
