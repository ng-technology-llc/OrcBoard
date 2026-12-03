/**
 * 看过领队的回复：页面在前台、屏幕上有领队的回复时，向后台报一次「已看」（POST /api/seen）。
 * 失败后 30 秒再试；连续失败 5 次就不再发，等领队状态变了再重新开始；报成功后同一轮不重复报。
 * 页面在后台时不报。不变式：没有类型断言（as const 除外）。
 */

import { useEffect, useRef, useState } from 'react';
import { postJSON } from '../../../../api/client';

export const SEEN_RETRY_MS = 30_000;
export const SEEN_MAX_FAILS = 5;

interface SeenState {
  done: boolean;
  inFlight: boolean;
  fails: number;
  nextAt: number;
  status: string;
  key: string;
}

export interface UseSeenInput {
  pane: string;
  /** 领队的状态词，状态变了重新开始 */
  status: string;
  /** 领队行上会随「已看」变的几项合在一起，变了也重新开始 */
  signature: string;
  /** 屏幕上现在有没有显示领队的回复 */
  replyShown: boolean;
}

export function useSeen({ pane, status, signature, replyShown }: UseSeenInput): void {
  const st = useRef<SeenState>({ done: false, inFlight: false, fails: 0, nextAt: 0, status: '', key: '' });
  const [tick, setTick] = useState(0);
  const [visible, setVisible] = useState(() => typeof document === 'undefined' || document.visibilityState === 'visible');

  useEffect(() => {
    const onChange = () => setVisible(document.visibilityState === 'visible');
    document.addEventListener('visibilitychange', onChange);
    return () => document.removeEventListener('visibilitychange', onChange);
  }, []);

  useEffect(() => {
    const s = st.current;
    if (s.status !== status) {
      // 从忙、等、空闲回到「已回复」：这一轮还没报过
      if (status === 'done' && s.status !== '' && s.status !== 'done') s.done = false;
      s.fails = 0;
      s.nextAt = 0;
      s.status = status;
    }
    if (s.key !== signature) {
      s.fails = 0;
      s.nextAt = 0;
      s.key = signature;
    }
    if (!visible || !replyShown || !pane || s.done || s.inFlight || s.fails >= SEEN_MAX_FAILS) return undefined;
    const wait = s.nextAt - Date.now();
    if (wait > 0) {
      const timer = setTimeout(() => setTick((t) => t + 1), wait);
      return () => clearTimeout(timer);
    }
    s.inFlight = true;
    postJSON('/api/seen', { pane }).then(
      () => {
        s.inFlight = false;
        s.done = true;
        s.fails = 0;
        setTick((t) => t + 1);
      },
      () => {
        s.inFlight = false;
        s.fails += 1;
        s.nextAt = Date.now() + SEEN_RETRY_MS;
        setTick((t) => t + 1);
      },
    );
    return undefined;
  }, [pane, status, signature, replyShown, visible, tick]);
}
