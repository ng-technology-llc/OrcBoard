/**
 * 领队「正在写」的那段话（#2592）：/api/events 的 stream 事件和 hello.stream 进这个小仓库，聊天页用 useLeadStream(窗格) 取。
 *
 * 规范：按 QueryClient 分仓库（同 events.ts 的 useSyncExternalStore 做法）；events.ts 只做接线，收、换、清、作废都在这里。
 * - stream 事件：同一 id 按 seq 只收更新的；hello：整份替换（没有 stream 字段当作空）；推送断开：清空。
 * - 作废和服务端一致：写完的收到后 30 秒、没写完的 60 秒没更新就不再给出，到点自己重画一次。
 * - 时刻按本机收到的时刻算，不按服务端的 updated_at，手机和看板主机的时钟差不进来。
 * - #2633：每段带看板给的 chat_turn（回合序号）和 via（来源），看板读到会话记录之前是 null、补上后再推一次。
 *   via 还是 null 的段先等最多 STREAM_VIA_WAIT_MS 再给出（从页面头一回收到这段算）：期间补上了就带着标题画，
 *   免得第一帧没有标题、补上后标题行冒出来；hello 重放已经给出的段不重新等。不合格的 chat_turn、via 当作 null。
 * 不变式：除 as const 外禁止一切类型断言。
 */

import { useCallback, useSyncExternalStore } from 'react';
import { useQueryClient, type QueryClient } from '@tanstack/react-query';
import { isBoolean, isNumber, isRecord, isString } from './guards';

export const STREAM_FINAL_TTL_MS = 30_000;
export const STREAM_OPEN_TTL_MS = 60_000;
/** via 还是 null 的段最多等这么久再给出（#2633） */
export const STREAM_VIA_WAIT_MS = 300;

/**
 * 一段：text 是到目前为止的全文；三个时刻是 UTC ISO 字符串（第一批到达、文字最近一次变化、这个回合第一批到达）；
 * chat_turn、via 是看板按会话记录给的回合序号和来源（#2633，和这段的正式消息在单聊记录里的 turn、via 相同），还没读到时是 null
 */
export interface LeadStreamSegment {
  id: string;
  turn: string;
  text: string;
  final: boolean;
  started_at: string;
  updated_at: string;
  turn_started_at: string;
  chat_turn: number | null;
  via: 'you' | 'event' | null;
}

/** 推送里的一段，chat_turn、via 还没认过 */
type RawSegment = Omit<LeadStreamSegment, 'chat_turn' | 'via'> & Record<string, unknown>;

interface Entry {
  segment: LeadStreamSegment;
  /** hello 里来的没有 seq，之后同一 id 的 stream 事件都收 */
  seq: number | null;
  receivedAt: number;
  /** 页面头一回收到这段的时刻（via 为 null 时从这里起等） */
  firstAt: number;
}

interface StreamStore {
  panes: Map<string, Map<string, Entry>>;
  /** 每个窗格给出去的列表；不变时是同一个数组 */
  views: Map<string, readonly LeadStreamSegment[]>;
  listeners: Set<() => void>;
  timer: ReturnType<typeof setTimeout> | null;
}

const EMPTY: readonly LeadStreamSegment[] = [];
const stores = new WeakMap<QueryClient, StreamStore>();

function getStore(queryClient: QueryClient): StreamStore {
  let store = stores.get(queryClient);
  if (!store) {
    store = { panes: new Map(), views: new Map(), listeners: new Set(), timer: null };
    stores.set(queryClient, store);
  }
  return store;
}

function isSegment(value: unknown): value is RawSegment {
  if (!isRecord(value)) return false;
  return (
    isString(value.id) &&
    value.id !== '' &&
    isString(value.turn) &&
    isString(value.text) &&
    isBoolean(value.final) &&
    isString(value.started_at) &&
    isString(value.updated_at) &&
    isString(value.turn_started_at)
  );
}

function pick(value: RawSegment): LeadStreamSegment {
  const turn = value.chat_turn;
  const via = value.via;
  return {
    id: value.id,
    turn: value.turn,
    text: value.text,
    final: value.final,
    started_at: value.started_at,
    updated_at: value.updated_at,
    turn_started_at: value.turn_started_at,
    chat_turn: isNumber(turn) && Number.isInteger(turn) && turn >= 0 ? turn : null,
    via: via === 'you' || via === 'event' ? via : null,
  };
}

/** via 还是 null、头一回收到还不满 STREAM_VIA_WAIT_MS：先不给出 */
const waiting = (entry: Entry, now: number): boolean => entry.segment.via === null && now < entry.firstAt + STREAM_VIA_WAIT_MS;

const ttl = (entry: Entry): number => (entry.segment.final ? STREAM_FINAL_TTL_MS : STREAM_OPEN_TTL_MS);

function startedMs(segment: LeadStreamSegment): number {
  const t = Date.parse(segment.started_at);
  return Number.isFinite(t) ? t : Number.POSITIVE_INFINITY;
}

/** 删掉作废的段，重算列表（还在等 via 的不给出），通知订阅者，排下一次作废或等到点 */
function commit(queryClient: QueryClient): void {
  const store = getStore(queryClient);
  const now = Date.now();
  let next: number | null = null;
  for (const [pane, entries] of store.panes) {
    for (const [id, entry] of entries) {
      const gone = entry.receivedAt + ttl(entry);
      const due = waiting(entry, now) ? Math.min(gone, entry.firstAt + STREAM_VIA_WAIT_MS) : gone;
      if (gone <= now) entries.delete(id);
      else if (next === null || due < next) next = due;
    }
    if (entries.size === 0) store.panes.delete(pane);
  }
  const views = new Map<string, readonly LeadStreamSegment[]>();
  for (const [pane, entries] of store.panes) {
    const list = Array.from(entries.values()).filter((e) => !waiting(e, now)).map((e) => e.segment);
    if (list.length === 0) continue;
    list.sort((a, b) => startedMs(a) - startedMs(b) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
    const old = store.views.get(pane);
    const same = old !== undefined && old.length === list.length && old.every((s, i) => s === list[i]);
    views.set(pane, same ? old : list);
  }
  const changed = views.size !== store.views.size || Array.from(views).some(([pane, list]) => store.views.get(pane) !== list);
  store.views = views;
  if (store.timer !== null) clearTimeout(store.timer);
  store.timer = next === null ? null : setTimeout(() => commit(queryClient), next - now);
  if (!changed) return;
  for (const listener of store.listeners) listener();
}

/** stream 事件：不合格的丢掉；同一 id 只收 seq 更新的 */
export function applyStreamEvent(queryClient: QueryClient, data: unknown): void {
  if (!isSegment(data) || !isRecord(data)) return;
  const { pane, seq } = data;
  if (!isString(pane) || pane === '' || !isNumber(seq) || !Number.isInteger(seq)) return;
  const store = getStore(queryClient);
  let entries = store.panes.get(pane);
  if (!entries) {
    entries = new Map();
    store.panes.set(pane, entries);
  }
  const prev = entries.get(data.id);
  if (prev && prev.seq !== null && seq <= prev.seq) return;
  const now = Date.now();
  entries.set(data.id, { segment: pick(data), seq, receivedAt: now, firstAt: prev?.firstAt ?? now });
  commit(queryClient);
}

/** hello：整份换成 hello.stream（没有这个字段当作空），不合格的条目丢掉；已经收到过的段沿用头一回收到的时刻 */
export function replaceStreamFromHello(queryClient: QueryClient, hello: unknown): void {
  const store = getStore(queryClient);
  const before = store.panes;
  store.panes = new Map();
  const raw = isRecord(hello) ? hello.stream : undefined;
  if (isRecord(raw)) {
    const now = Date.now();
    for (const [pane, list] of Object.entries(raw)) {
      if (pane === '' || !Array.isArray(list)) continue;
      const entries = new Map<string, Entry>();
      for (const item of list) {
        if (!isSegment(item)) continue;
        const firstAt = before.get(pane)?.get(item.id)?.firstAt ?? now;
        entries.set(item.id, { segment: pick(item), seq: null, receivedAt: now, firstAt });
      }
      if (entries.size > 0) store.panes.set(pane, entries);
    }
  }
  commit(queryClient);
}

/** 推送断开那一刻：不留停住的半段 */
export function clearStream(queryClient: QueryClient): void {
  const store = getStore(queryClient);
  if (store.panes.size === 0 && store.timer === null) return;
  store.panes = new Map();
  commit(queryClient);
}

/** 这个窗格没作废的段，按 started_at 排 */
export function useLeadStream(pane: string): readonly LeadStreamSegment[] {
  const queryClient = useQueryClient();
  const subscribe = useCallback(
    (onStoreChange: () => void) => {
      const store = getStore(queryClient);
      store.listeners.add(onStoreChange);
      return () => {
        store.listeners.delete(onStoreChange);
      };
    },
    [queryClient],
  );
  const getSnapshot = useCallback(() => getStore(queryClient).views.get(pane) ?? EMPTY, [queryClient, pane]);
  return useSyncExternalStore(subscribe, getSnapshot, () => EMPTY);
}
