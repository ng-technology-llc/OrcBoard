/**
 * 存储清理画面的数据与动作：读 /api/resources、轮询、检查、清理、停止、「正在看」信标。
 *
 * - 检查或清理在跑时、以及空闲时都每 3 秒读一次；页面在后台时不读。
 * - 清理结束后列表停在清理留下的样子，不因服务端新数据重载，直到点「重新检查」。
 * - 看板重启后服务端的快照是空的，页面上还留着重启前的列表：标成失效，不拿空列表盖掉。
 * 不变式：没有类型断言（as const 除外）；不引用 Radix。
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { getJSON, postJSON } from '../../api/client';
import { focusAction } from '../../actions/focus';
import { resourcesCheckAction } from '../../actions/resources-check';
import { resourcesCleanAction } from '../../actions/resources-clean';
import { resourcesCleanStopAction } from '../../actions/resources-clean-stop';
import { useAction } from '../../actions/useAction';
import { parseResources, type ResData } from './resourcesModel';

const POLL_MS = 3000;
const VIEWING_MS = 30000;

function pageHidden(): boolean {
  return typeof document !== 'undefined' && (document.hidden || document.visibilityState === 'hidden');
}

export interface PanelOptions {
  offline: boolean;
  remote: boolean;
}

export interface Known {
  cleanable: string;
  cause: string;
}

export interface Panel {
  data: ResData | null;
  /** 读不到回包时的原因（网络失败） */
  loadError: string | null;
  stale: boolean;
  /** 这个页面发出的检查或清理请求还没回来 */
  checking: boolean;
  cleaningBusy: boolean;
  stopping: boolean;
  stopError: string | null;
  cleanError: string | null;
  /** 清理这一类动作不能用时的原因（远程、断线），能用时为 null */
  cleanBlock: string | null;
  checkBlock: string | null;
  known: Readonly<Record<string, Known>>;
  recheck: () => void;
  clean: (ids: string[]) => void;
  stop: () => void;
  focusPane: (pane: string) => void;
}

export function useResourcesPanel({ offline, remote }: PanelOptions): Panel {
  const [data, setData] = useState<ResData | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [stale, setStale] = useState(false);
  const [checking, setChecking] = useState(false);
  const [cleaningBusy, setCleaningBusy] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [stopError, setStopError] = useState<string | null>(null);
  const [cleanError, setCleanError] = useState<string | null>(null);
  const [known, setKnown] = useState<Record<string, Known>>({});

  const frozenRef = useRef(false);
  const dataRef = useRef<ResData | null>(null);
  const busyRef = useRef(false);
  const aliveRef = useRef(true);

  const checkAct = useAction(resourcesCheckAction, { isOffline: offline });
  const cleanAct = useAction(resourcesCleanAction, { isOffline: offline, device: { remote } });
  const stopAct = useAction(resourcesCleanStopAction, { isOffline: offline, device: { remote } });
  const focusAct = useAction(focusAction, { isOffline: offline });

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  const apply = useCallback((raw: unknown) => {
    const next = parseResources(raw);
    if (!next || !aliveRef.current) return;
    setLoadError(null);
    const prev = dataRef.current;
    const live = next.state === 'running' || next.state === 'cleaning' || next.state === 'waiting' || next.state === 'error';
    const emptied = next.checkedAt === null && !live && next.state !== 'stale';
    if (emptied && prev && prev.items.length > 0) {
      setStale(true);
      setData(prev.clean === next.clean || !next.clean ? prev : { ...prev, clean: next.clean });
      return;
    }
    setStale(next.state === 'stale');
    dataRef.current = next;
    setData(next);
    setKnown((old) => {
      const merged: Record<string, Known> = { ...old };
      for (const item of next.items) merged[item.id] = { cleanable: item.cleanable, cause: item.cause };
      return merged;
    });
    if (next.state !== 'cleaning' && next.state !== 'running' && next.clean?.step === 'done') {
      frozenRef.current = true;
      if (busyRef.current) {
        busyRef.current = false;
        setCleaningBusy(false);
      }
    }
    if (next.state !== 'cleaning') setStopping(false);
  }, []);

  const fetchOnce = useCallback(
    async (force: boolean): Promise<void> => {
      if (pageHidden()) return;
      if (frozenRef.current && !force) return;
      try {
        const raw = await getJSON<unknown>('/api/resources');
        apply(raw);
      } catch (err) {
        if (aliveRef.current) setLoadError(err instanceof Error ? err.message : '无法读取存储清理');
      }
    },
    [apply],
  );

  useEffect(() => {
    void fetchOnce(true);
    const timer = setInterval(() => {
      void fetchOnce(false);
    }, POLL_MS);
    const onVisible = (): void => {
      if (!pageHidden()) void fetchOnce(false);
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [fetchOnce]);

  // 打开时和之后每 30 秒告诉后台「有人在看」；页面在后台时不发
  useEffect(() => {
    const send = (): void => {
      if (pageHidden()) return;
      postJSON<unknown>('/api/resources/viewing', {}).catch(() => undefined);
    };
    send();
    const timer = setInterval(send, VIEWING_MS);
    const onVisible = (): void => send();
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, []);

  const recheck = useCallback(() => {
    frozenRef.current = false;
    setChecking(true);
    setCleanError(null);
    void (async () => {
      await checkAct.run({});
      await fetchOnce(true);
      if (aliveRef.current) setChecking(false);
    })();
  }, [checkAct, fetchOnce]);

  const clean = useCallback(
    (ids: string[]) => {
      if (ids.length === 0) return;
      frozenRef.current = false;
      busyRef.current = true;
      setCleaningBusy(true);
      setCleanError(null);
      const current = dataRef.current;
      const params: { ids: string[]; check_id?: string; checked_at?: number } = { ids };
      if (current && current.checkId) params.check_id = current.checkId;
      if (current && current.checkedAt !== null) params.checked_at = current.checkedAt;
      void (async () => {
        await cleanAct.run(params);
        busyRef.current = false;
        if (aliveRef.current) setCleaningBusy(false);
        await fetchOnce(true);
      })();
    },
    [cleanAct, fetchOnce],
  );

  const stop = useCallback(() => {
    setStopping(true);
    setStopError(null);
    void (async () => {
      const res = await stopAct.run({});
      if (res === undefined && aliveRef.current && !stopAct.disabled) {
        setStopping(false);
        setStopError('停止没有送到服务端，可以再点一次');
      }
      await fetchOnce(true);
    })();
  }, [stopAct, fetchOnce]);

  const focusPane = useCallback(
    (pane: string) => {
      void focusAct.run({ pane });
    },
    [focusAct],
  );

  return {
    data,
    loadError,
    stale,
    checking,
    cleaningBusy,
    stopping,
    stopError,
    cleanError: cleanError ?? cleanAct.errorMessage,
    cleanBlock: cleanAct.disabled ? cleanAct.disabledReason : null,
    checkBlock: checkAct.disabled ? checkAct.disabledReason : null,
    known,
    recheck,
    clean,
    stop,
    focusPane,
  };
}
