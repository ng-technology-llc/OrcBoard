/**
 * 看板事件推送（SSE）接入 Hook
 *
 * 规范：只挂在 App 根上；只在页面可见且浏览器支持 EventSource 时连接 GET /api/events；
 * open 后视为连着，连接关闭或连续出错超过 10 秒视为断开并 15 秒后重连；
 * 收到 hello / board / live / chat 按守卫校验后更新缓存或触发重取，且早发晚到的看板数据不覆盖更新的 live。
 * board 事件带指纹（#2701）：看板按 sig 由 board-age.ts 决定重取还是只走时长，简报按 catchup_sig 和回包的 sig 比；没有指纹的照旧重取。
 * 领队「正在写」的段（stream 事件、hello.stream）交给 stream.ts，断开时清空（#2592）；这里只接线。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { useCallback, useEffect, useSyncExternalStore } from 'react';
import { useQueryClient, type QueryClient } from '@tanstack/react-query';
import { BOARD_QUERY_KEY } from './board';
import { createBoardSync } from './board-age';
import { isBoolean, isNumber, isRecord, isString } from './guards';
import { applyStreamEvent, clearStream, replaceStreamFromHello } from './stream';
import type { Board, Lead } from './types';

export const EVENTS_URL = '/api/events';
export const EVENTS_RETRY_DELAY_MS = 15_000;
export const EVENTS_ERROR_TIMEOUT_MS = 10_001;

const CATCHUP_QUERY_KEY = ['catchup'] as const;

type LeadActivity = NonNullable<Lead>['activity'];

interface LiveFields {
  status: string;
  label: string;
  for_seconds: number;
  activity: LeadActivity;
}

interface LiveEvent extends LiveFields {
  pane: string;
  seq: number;
}

interface HelloEvent {
  rev: number;
  live: Record<string, unknown>;
}

interface BoardEvent {
  rev: number;
  /** 旧后台没有这两个指纹 */
  sig?: unknown;
  catchup_sig?: unknown;
}

interface ChatEvent {
  pane: string;
}

interface TrackedLive {
  streamGen: number;
  seq: number | null;
  order: number;
  fields: LiveFields;
}

interface EventsStore {
  connected: boolean;
  listeners: Set<() => void>;
}

const stores = new WeakMap<QueryClient, EventsStore>();

function getStore(queryClient: QueryClient): EventsStore {
  let store = stores.get(queryClient);
  if (!store) {
    store = {
      connected: false,
      listeners: new Set(),
    };
    stores.set(queryClient, store);
  }
  return store;
}

function setStoreConnected(queryClient: QueryClient, next: boolean): void {
  const store = getStore(queryClient);
  if (store.connected === next) return;
  store.connected = next;
  for (const listener of store.listeners) {
    listener();
  }
}

export function useEventsConnected(): boolean {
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
  const getSnapshot = useCallback(() => getStore(queryClient).connected, [queryClient]);
  return useSyncExternalStore(subscribe, getSnapshot, () => false);
}

function isNullableString(value: unknown): value is string | null {
  return value === null || isString(value);
}

function isFiniteNumber(value: unknown): value is number {
  return isNumber(value) && Number.isFinite(value);
}

function isNullableNumber(value: unknown): value is number | null {
  return value === null || isFiniteNumber(value);
}

function isActivity(value: unknown): value is LeadActivity {
  if (value === null) return true;
  if (!isRecord(value)) return false;
  return (
    isNullableString(value.tool) &&
    isNullableString(value.what) &&
    isNullableNumber(value.tool_seconds) &&
    isBoolean(value.tool_running) &&
    isNullableString(value.said) &&
    isNullableNumber(value.said_seconds) &&
    isNullableNumber(value.read_seconds)
  );
}

function isLiveFields(value: unknown): value is LiveFields {
  if (!isRecord(value)) return false;
  return (
    isString(value.status) &&
    isString(value.label) &&
    isFiniteNumber(value.for_seconds) &&
    isActivity(value.activity)
  );
}

function isLiveEvent(value: unknown): value is LiveEvent {
  if (!isLiveFields(value) || !isRecord(value)) return false;
  return (
    isString(value.pane) &&
    value.pane !== '' &&
    isFiniteNumber(value.seq) &&
    Number.isInteger(value.seq)
  );
}

function isHelloEvent(value: unknown): value is HelloEvent {
  if (!isRecord(value)) return false;
  return (
    isFiniteNumber(value.rev) &&
    Number.isInteger(value.rev) &&
    isRecord(value.live)
  );
}

function isBoardEvent(value: unknown): value is BoardEvent {
  if (!isRecord(value)) return false;
  return isFiniteNumber(value.rev) && Number.isInteger(value.rev);
}

function isChatEvent(value: unknown): value is ChatEvent {
  if (!isRecord(value)) return false;
  return isString(value.pane) && value.pane !== '';
}

function parseEventData(event: Event): unknown {
  if (!(event instanceof MessageEvent)) return undefined;
  if (typeof event.data !== 'string') return undefined;
  try {
    return JSON.parse(event.data);
  } catch {
    return undefined;
  }
}

function applyLiveMapToBoard(
  old: Board | undefined,
  patches: ReadonlyMap<string, LiveFields>,
): Board | undefined {
  if (!old?.board || patches.size === 0) return old;
  let changed = false;
  const nextProjects = old.board.projects.map((project) => {
    const lead = project.lead;
    if (!lead) return project;
    const fields = patches.get(lead.pane);
    if (!fields) return project;
    changed = true;
    return {
      ...project,
      lead: {
        ...lead,
        status: fields.status,
        label: fields.label,
        for_seconds: fields.for_seconds,
        activity: fields.activity,
      },
    };
  });
  if (!changed) return old;
  return {
    ...old,
    board: {
      ...old.board,
      projects: nextProjects,
    },
  };
}

/** 简报的指纹和缓存里那份回包的不同、或任一方没有指纹，就重取那一路 */
function refetchChangedCatchup(queryClient: QueryClient, sig: unknown): void {
  for (const query of queryClient.getQueryCache().findAll({ queryKey: CATCHUP_QUERY_KEY })) {
    const data = query.state.data;
    if (isString(sig) && isRecord(data) && data.sig === sig) continue;
    void queryClient.invalidateQueries({ queryKey: query.queryKey, exact: true }, { cancelRefetch: false });
  }
}

export function useBoardEvents(): void {
  const queryClient = useQueryClient();

  useEffect(() => {
    if (typeof window === 'undefined' || typeof document === 'undefined' || typeof EventSource !== 'function') {
      return;
    }

    let source: EventSource | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let errorTimer: ReturnType<typeof setTimeout> | null = null;
    let disposed = false;
    let currentStreamGen = 0;
    let order = 0;
    const latestLiveByPane = new Map<string, TrackedLive>();
    const fetchStartOrder = new Map<string, number>();
    const boardSync = createBoardSync(queryClient);

    const unsubscribeCache = queryClient.getQueryCache().subscribe((event) => {
      if (disposed || event.type !== 'updated') return;
      const { query, action } = event;
      if (query.queryKey[0] !== BOARD_QUERY_KEY[0]) return;
      if (action.type === 'fetch') {
        fetchStartOrder.set(query.queryHash, ++order);
        boardSync.onFetch(query);
        return;
      }
      if (action.type === 'error') boardSync.onError(query);
      if (action.type === 'success' && !action.manual) {
        boardSync.onSuccess(query);
        const startedAtOrder = fetchStartOrder.get(query.queryHash) ?? 0;
        const patches = new Map<string, LiveFields>();
        for (const [pane, entry] of latestLiveByPane.entries()) {
          if (entry.order > startedAtOrder) {
            patches.set(pane, entry.fields);
          }
        }
        if (patches.size > 0) {
          queryClient.setQueriesData<Board>(
            { queryKey: query.queryKey, exact: true },
            (old) => applyLiveMapToBoard(old, patches),
          );
        }
      }
    });

    const clearTimers = () => {
      if (retryTimer !== null) {
        clearTimeout(retryTimer);
        retryTimer = null;
      }
      if (errorTimer !== null) {
        clearTimeout(errorTimer);
        errorTimer = null;
      }
    };

    const closeSource = () => {
      clearTimers();
      if (source !== null) {
        const closing = source;
        source = null;
        closing.close();
      }
      setStoreConnected(queryClient, false);
      clearStream(queryClient);
    };

    const scheduleReconnect = () => {
      if (disposed || document.visibilityState !== 'visible') return;
      if (retryTimer !== null) return;
      retryTimer = setTimeout(() => {
        retryTimer = null;
        openSource();
      }, EVENTS_RETRY_DELAY_MS);
    };

    const disconnectAndRetry = () => {
      closeSource();
      scheduleReconnect();
    };

    const openSource = () => {
      if (disposed || source !== null || retryTimer !== null) return;
      if (document.visibilityState !== 'visible') return;

      const es = new EventSource(EVENTS_URL);
      source = es;

      es.addEventListener('open', () => {
        if (disposed || source !== es) return;
        if (errorTimer !== null) {
          clearTimeout(errorTimer);
          errorTimer = null;
        }
        currentStreamGen += 1;
        setStoreConnected(queryClient, true);
      });

      es.addEventListener('error', () => {
        if (disposed || source !== es) return;
        if (es.readyState === es.CLOSED) {
          disconnectAndRetry();
          return;
        }
        if (errorTimer === null) {
          errorTimer = setTimeout(() => {
            errorTimer = null;
            if (disposed || source !== es) return;
            disconnectAndRetry();
          }, EVENTS_ERROR_TIMEOUT_MS);
        }
      });

      es.addEventListener('hello', (event) => {
        if (disposed || source !== es) return;
        const parsed = parseEventData(event);
        if (!isHelloEvent(parsed)) return;
        replaceStreamFromHello(queryClient, parsed);
        boardSync.reset();

        // 新连接重算 seq，清掉上一条旧连接留下的快照
        for (const [pane, entry] of latestLiveByPane.entries()) {
          if (entry.streamGen !== currentStreamGen) {
            latestLiveByPane.delete(pane);
          }
        }

        const patches = new Map<string, LiveFields>();
        for (const [pane, rawFields] of Object.entries(parsed.live)) {
          if (pane === '' || !isLiveFields(rawFields)) continue;
          const fields: LiveFields = {
            status: rawFields.status,
            label: rawFields.label,
            for_seconds: rawFields.for_seconds,
            activity: rawFields.activity,
          };
          const seq = isRecord(rawFields) && isFiniteNumber(rawFields.seq) && Number.isInteger(rawFields.seq)
            ? rawFields.seq
            : null;
          latestLiveByPane.set(pane, {
            streamGen: currentStreamGen,
            seq,
            order: ++order,
            fields,
          });
          patches.set(pane, fields);
        }

        if (patches.size > 0) {
          queryClient.setQueriesData<Board>(
            { queryKey: BOARD_QUERY_KEY },
            (old) => applyLiveMapToBoard(old, patches),
          );
        }
        void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY }, { cancelRefetch: false });
        void queryClient.invalidateQueries({ queryKey: ['peek'] }, { cancelRefetch: false });
      });

      es.addEventListener('board', (event) => {
        if (disposed || source !== es) return;
        const parsed = parseEventData(event);
        if (!isBoardEvent(parsed)) return;
        boardSync.onBoardEvent(isString(parsed.sig) ? parsed.sig : undefined);
        refetchChangedCatchup(queryClient, parsed.catchup_sig);
      });

      es.addEventListener('live', (event) => {
        if (disposed || source !== es) return;
        const parsed = parseEventData(event);
        if (!isLiveEvent(parsed)) return;

        const prev = latestLiveByPane.get(parsed.pane);
        if (prev && prev.streamGen === currentStreamGen && prev.seq !== null && parsed.seq <= prev.seq) {
          return;
        }

        const fields: LiveFields = {
          status: parsed.status,
          label: parsed.label,
          for_seconds: parsed.for_seconds,
          activity: parsed.activity,
        };
        latestLiveByPane.set(parsed.pane, {
          streamGen: currentStreamGen,
          seq: parsed.seq,
          order: ++order,
          fields,
        });
        const patches = new Map<string, LiveFields>([[parsed.pane, fields]]);
        queryClient.setQueriesData<Board>(
          { queryKey: BOARD_QUERY_KEY },
          (old) => applyLiveMapToBoard(old, patches),
        );
      });

      es.addEventListener('stream', (event) => {
        if (disposed || source !== es) return;
        applyStreamEvent(queryClient, parseEventData(event));
      });

      es.addEventListener('chat', (event) => {
        if (disposed || source !== es) return;
        const parsed = parseEventData(event);
        if (!isChatEvent(parsed)) return;
        void queryClient.invalidateQueries({ queryKey: ['peek', parsed.pane] }, { cancelRefetch: false });
        void queryClient.invalidateQueries({ queryKey: ['terminal-peek', parsed.pane] }, { cancelRefetch: false });
      });
    };

    const onVisibilityChange = () => {
      if (disposed) return;
      if (document.visibilityState === 'visible') {
        openSource();
      } else {
        closeSource();
      }
    };

    document.addEventListener('visibilitychange', onVisibilityChange);
    openSource();

    return () => {
      disposed = true;
      document.removeEventListener('visibilitychange', onVisibilityChange);
      unsubscribeCache();
      closeSource();
    };
  }, [queryClient]);
}
