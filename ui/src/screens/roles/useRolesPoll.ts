/**
 * 角色模型表的轮询（负责单：S22）
 *
 * 打开页面拉取一次，之后每 60 秒拉取一次；页面隐藏时不拉取；
 * 切回前台时，若数据已超过 60 秒则立即拉取（staleTime 与轮询周期相同）。
 * #2677：「此刻会用谁」（now）不是按这张表算的，或应用以后还没拿到一致的 now 时，每 5 秒拉取一次，
 * 最多 12 次（1 分钟），之后回到 60 秒。按次数算，页面在后台的时间不占这 1 分钟。
 * 依据：docs/design/roles-page.md 第 4 节。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useEffect, useState } from 'react';
import { hashKey, useQuery, useQueryClient } from '@tanstack/react-query';
import { fetchRoles } from '../../api/endpoints/roles';
import type { ApiRoles } from '../../api/gen/endpoints/roles';

export const ROLES_POLL_MS = 60_000;
const CHECK_POLL_MS = 5_000;
const CHECK_MAX_READS = 12;

const ROLES_KEY = ['roles'] as const;
const ROLES_HASH = hashKey(ROLES_KEY);

interface ReadCounts {
  dataUpdateCount: number;
  errorUpdateCount: number;
}

interface Check {
  /** 应用以后还没拿到一致的 now */
  applied: boolean;
  sha256: string | null | undefined;
  /** 开始核对时已经读过几次；不在核对时为 null */
  from: number | null;
}

const NOT_CHECKING: Check = { applied: false, sha256: undefined, from: null };

function readsOf(state: ReadCounts): number {
  return state.dataUpdateCount + state.errorUpdateCount;
}

/** now 是按这张表算的；哈希都为 null（没有本机改过的表）也算 */
function nowMatches(data: ApiRoles | undefined): boolean {
  return data?.now !== undefined && data.now.sha256 === data.sha256;
}

/** 读到或写入一份新的表以后还要不要核对；又写了一次，或表换了，重新算 1 分钟 */
function nextCheck(prev: Check, data: ApiRoles | undefined, reads: number, written: boolean): Check {
  const matches = nowMatches(data);
  const applied = !matches && (written || prev.applied);
  if (!applied && (matches || data?.now === undefined)) return NOT_CHECKING;
  const restart = written || prev.from === null || prev.sha256 !== data?.sha256;
  return { applied, sha256: data?.sha256, from: restart ? reads : prev.from };
}

export function useRolesPoll() {
  const queryClient = useQueryClient();
  const [check, setCheck] = useState<Check>(() => {
    const state = queryClient.getQueryState<ApiRoles>(ROLES_KEY);
    return state ? nextCheck(NOT_CHECKING, state.data, readsOf(state), false) : NOT_CHECKING;
  });

  useEffect(
    () =>
      queryClient.getQueryCache().subscribe((event) => {
        if (event.type !== 'updated' || event.action.type !== 'success' || event.query.queryHash !== ROLES_HASH) return;
        const state = queryClient.getQueryState<ApiRoles>(ROLES_KEY);
        if (!state) return;
        // 只有「应用」成功时用 setQueryData 写缓存（useRolesDraft.ts），那次事件带 manual
        const written = event.action.manual === true;
        setCheck((prev) => nextCheck(prev, state.data, readsOf(state), written));
      }),
    [queryClient],
  );

  const query = useQuery({
    queryKey: ROLES_KEY,
    // 不传 signal：StrictMode 下第一次挂载的请求若被取消，会多发一次同样的请求
    queryFn: () => fetchRoles(),
    refetchInterval: ({ state }) =>
      check.from !== null && readsOf(state) - check.from < CHECK_MAX_READS ? CHECK_POLL_MS : ROLES_POLL_MS,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
    staleTime: ROLES_POLL_MS,
    retry: false,
  });

  const data = query.data;
  const matches = nowMatches(data);
  return {
    query,
    /** 和这张表一致的「此刻会用谁」 */
    now: matches ? data?.now : undefined,
    /** 写「正在核对…」；读不到（now_error）时只在页头写原因 */
    checking: !matches && !data?.now_error && (data?.now !== undefined || check.applied),
  };
}
