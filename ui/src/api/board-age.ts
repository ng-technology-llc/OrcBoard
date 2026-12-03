/**
 * 看板时长在本地走，按指纹决定重取（#2701）
 *
 * 规范：
 * - 「随时间增长的秒数」字段表的唯一出处是 docs/contract/board-age-fields.json（后台算指纹时剔除的就是它），这里的常量和它一字不差。
 * - 收到 board 事件：指纹和某个看板查询上次取到时的相同就不取，只把那份数据的时长加上过去的秒数；其余情况照旧重取。
 * 不变式：除 as const 外禁止一切类型断言。
 */

import type { Query, QueryClient } from '@tanstack/react-query';
import { BOARD_QUERY_KEY, BOARD_SLOW_INTERVAL_MS } from './board';
import { isNumber, isRecord } from './guards';
import type { Board } from './types';

export const BOARD_AGE_FIELDS = [
  'for_seconds',
  'read_seconds',
  'said_seconds',
  'tool_seconds',
  'closed_ago',
  'inferred_seconds',
  'age_seconds',
  'issue_closed_ago',
  'merged_ago',
  'updated_seconds',
  'seen_seconds',
] as const;

const AGE_FIELDS: ReadonlySet<string> = new Set(BOARD_AGE_FIELDS);

function add(value: number, seconds: number): number {
  return Number.isInteger(value) ? Math.round(value + seconds) : value + seconds;
}

/** 就地加，只用在刚克隆出来的那份上 */
function ageInPlace(node: unknown, seconds: number): void {
  if (Array.isArray(node)) {
    for (const item of node) ageInPlace(item, seconds);
    return;
  }
  if (!isRecord(node)) return;
  for (const [key, value] of Object.entries(node)) {
    if (isNumber(value)) {
      if (AGE_FIELDS.has(key)) node[key] = add(value, seconds);
    } else {
      ageInPlace(value, seconds);
    }
  }
}

/** 返回过了 seconds 秒以后的看板；updated_seconds 置 0，因为收到 board 事件说明后台刚建完一圈 */
export function ageBoard(data: Board, seconds: number): Board {
  const board = structuredClone(data.board);
  ageInPlace(board, seconds);
  return {
    ...data,
    board,
    collected_seconds: data.collected_seconds === null ? null : add(data.collected_seconds, seconds),
    started_seconds: add(data.started_seconds, seconds),
    updated_seconds: 0,
  };
}

interface Track {
  /** 在路上的这次请求由哪个指纹触发；不是 board 事件触发的没有 */
  pending?: string;
  /** 已经取到内容的指纹；取失败就清掉，下一个事件再取 */
  sig?: string;
  /** 上次从后台取到的时刻 */
  fetchedAt: number;
  /** 时长已经算到的时刻 */
  agedAt: number;
}

export interface BoardSync {
  onFetch: (query: Query) => void;
  onSuccess: (query: Query) => void;
  onError: (query: Query) => void;
  /** 收到 board 事件；旧后台的事件没有 sig */
  onBoardEvent: (sig: string | undefined) => void;
  /** 推送重连：记住的指纹全部作废 */
  reset: () => void;
}

/** 每个看板查询各记各的指纹和时刻 */
export function createBoardSync(queryClient: QueryClient): BoardSync {
  let tracks = new WeakMap<Query, Track>();
  let trigger: string | undefined;

  const trackOf = (query: Query): Track => {
    let track = tracks.get(query);
    if (!track) {
      track = { fetchedAt: 0, agedAt: 0 };
      tracks.set(query, track);
    }
    return track;
  };

  const refetch = (query: Query, sig: string | undefined): void => {
    // 请求在 invalidateQueries 里同步发出，onFetch 这时读到 trigger；已有请求在路上时不会再发，这个 sig 也就不记
    trigger = sig;
    void queryClient.invalidateQueries({ queryKey: query.queryKey, exact: true }, { cancelRefetch: false });
    trigger = undefined;
  };

  return {
    onFetch: (query) => {
      trackOf(query).pending = trigger;
    },
    onSuccess: (query) => {
      const track = trackOf(query);
      if (track.pending !== undefined) track.sig = track.pending;
      track.pending = undefined;
      track.fetchedAt = track.agedAt = Date.now();
    },
    onError: (query) => {
      const track = trackOf(query);
      track.pending = track.sig = undefined;
    },
    onBoardEvent: (sig) => {
      const now = Date.now();
      for (const query of queryClient.getQueryCache().findAll({ queryKey: BOARD_QUERY_KEY })) {
        const track = tracks.get(query);
        const data = queryClient.getQueryData<Board>(query.queryKey);
        if (
          sig === undefined ||
          data === undefined ||
          track?.sig !== sig ||
          // setQueryData 每次都让查询库重新数 30 秒，备用轮询到不了点，在这里补；取绝对值是防本机时钟被调回去
          Math.abs(now - track.fetchedAt) >= BOARD_SLOW_INTERVAL_MS ||
          // 出错状态不在指纹里，而 board 事件说明后台已恢复，马上取一次好让出错提示消失
          data.error ||
          data.herdr_state
        ) {
          refetch(query, sig);
          continue;
        }
        // 只加整秒，余数留到下一次，整数字段反复取整才不会攒出偏差
        const seconds = Math.max(0, Math.round((now - track.agedAt) / 1000));
        track.agedAt += seconds * 1000;
        queryClient.setQueryData<Board>(query.queryKey, ageBoard(data, seconds));
      }
    },
    reset: () => {
      tracks = new WeakMap();
    },
  };
}
