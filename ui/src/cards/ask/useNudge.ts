/**
 * 「催领队确认」：一键发出一条提醒，留撤回窗口，刚点过按钮暂时停用
 * 不变式：没有类型断言（as const 除外）。
 */

import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { acquireAnswerUndoGuard, releaseAnswerUndoGuard } from '../../api/version';
import { nudgeText } from './ask-model';
import type { AskView } from './ask-model';
import {
  clearPending,
  loadPending,
  makeRecord,
  postReply,
  readReceipt,
  savePending,
  withdrawItem,
} from './ask-send';
import type { SendRecord } from './ask-send';

/** 催领队确认发出后按钮停用这么久，防止一路连点；撤回窗口更长，期间再点是重发 */
export const NUDGE_LOCK_MS = 2000;

export interface Nudge {
  /** 撤回窗口截止（毫秒），没有在途的提醒时 null */
  deadline: number | null;
  /** 按钮停用到这个时刻（毫秒） */
  lockEnd: number | null;
  pending: boolean;
  locked: boolean;
  send: () => void;
  /** 在途的提醒按同一个编号撤回；撤不回时 resolve 为 false（提醒已发出） */
  withdrawPending: () => Promise<boolean>;
}

export function useNudge(
  key: string,
  pane: string,
  view: AskView,
  now: number,
  onError: (err: unknown) => void,
): Nudge {
  const [rec, setRec] = useState<SendRecord | null>(() => loadPending(key, 'nudge', Date.now()));
  const [withdrawing, setWithdrawing] = useState(0);
  const [, bump] = useState(0);
  const inflight = useRef<Promise<void> | null>(null);
  const lockEnd = rec ? Math.min(rec.deadline, rec.at + NUDGE_LOCK_MS) : null;
  const pending = rec !== null && now < rec.deadline;
  const locked = lockEnd !== null && now < lockEnd;

  // 停用期到期时独立触发重排，避免被 useDeadlineTick 的单次最小截止时刻挡住
  useEffect(() => {
    if (lockEnd === null || !locked) return;
    const timer = setTimeout(() => bump((n) => n + 1), Math.max(0, lockEnd - Date.now()) + 30);
    return () => clearTimeout(timer);
  }, [lockEnd, locked]);

  useEffect(() => {
    if (!rec) return;
    if (!pending || rec.deadline <= Date.now()) {
      setRec(null);
      clearPending(key, 'nudge');
      return;
    }
    const timer = setTimeout(() => {
      setRec((cur) => (cur && cur.itemId === rec.itemId ? null : cur));
      clearPending(key, 'nudge');
    }, Math.max(0, rec.deadline - Date.now()) + 30);
    return () => clearTimeout(timer);
  }, [rec, pending, key]);

  const guardActive = pending || withdrawing > 0;
  const guardKey = `nudge:${useId()}:${key}`;
  useLayoutEffect(() => {
    if (!guardActive) return;
    acquireAnswerUndoGuard(guardKey);
    return () => {
      releaseAnswerUndoGuard(guardKey);
    };
  }, [guardActive, guardKey]);

  const withdrawPending = useCallback((): Promise<boolean> => {
    if (!rec || !pending) return Promise.resolve(true);
    const old = rec.itemId;
    setRec(null);
    clearPending(key, 'nudge');
    setWithdrawing((n) => n + 1);
    return withdrawItem({ pane, id: old }, inflight.current)
      .then(
        () => true,
        () => false,
      )
      .finally(() => setWithdrawing((n) => Math.max(0, n - 1)));
  }, [key, pane, pending, rec]);

  const send = useCallback(() => {
    if (locked) return;
    if (rec && pending) void withdrawPending();
    const next = makeRecord('nudge', key, { label: '催领队确认' }, Date.now());
    setRec(next);
    savePending(key, next);
    const call = postReply({ pane, text: nudgeText(view), item_id: next.itemId });
    inflight.current = call.then(() => undefined, () => undefined);
    call.then(
      (res) => {
        const { deadline } = readReceipt(res);
        if (deadline === null) return;
        const updated = { ...next, deadline };
        setRec((cur) => (cur && cur.itemId === next.itemId ? updated : cur));
        savePending(key, updated);
      },
      (err: unknown) => {
        setRec(null);
        clearPending(key, 'nudge');
        onError(err);
      },
    );
  }, [key, locked, onError, pane, pending, rec, view, withdrawPending]);

  return { deadline: rec?.deadline ?? null, lockEnd, pending, locked, send, withdrawPending };
}
