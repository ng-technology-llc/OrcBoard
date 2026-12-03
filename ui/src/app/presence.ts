/**
 * 页面前台心跳（#2557）：真人在前台用着看板时，定时向后台报 POST /api/presence {"visible": true}。
 *
 * 规范：
 * - 算「开着」要同时满足：页面可见；最近 5 分钟内有过 pointerdown、keydown、touchstart 或 wheel
 *   （页面打开、切回前台都算一次操作；scroll 不算操作，避免消息列表等程序滚动误报）；
 *   navigator.webdriver 不为真（领队的线上核对用无头浏览器，不算有人在用）。
 * - 变成开着时立即报一次 true，之后每 30 秒一次；变成不开着（转后台、5 分钟没操作）时立即报一次 false，之后停发。
 *   转后台那次用 fetch 的 keepalive，标签页随时可能被收起或关掉。
 * - 断线、只读实例（403）、请求失败：静默，不提示，不重试补发。
 * - 后台判「开着」的窗口见 common/presence.py 的 OPEN_SECONDS（75 秒）；说明见 docs/web-push.md「正开着看板怎么算」。
 *
 * 不变式：除 as const 外禁止一切类型断言。心跳失败不影响页面其他功能。
 */

import { useEffect } from 'react';
import { presenceAction } from '../actions/presence';

/** 开着时每 30 秒报一次 */
export const PRESENCE_BEAT_MS = 30_000;
/** 最近 5 分钟内有过操作才算有人在用 */
export const PRESENCE_IDLE_MS = 5 * 60_000;

const ACTIVITY_EVENTS = ['pointerdown', 'keydown', 'touchstart', 'wheel'] as const;

function automated(): boolean {
  return typeof navigator !== 'undefined' && navigator.webdriver === true;
}

function ignore(): void {
  // 心跳失败静默：不提示、不重试
}

function sendOpen(): void {
  try {
    void presenceAction.run?.({ visible: true }).catch(ignore);
  } catch {
    ignore();
  }
}

function sendClosed(): void {
  // postJSON 不带 keepalive，这一次直接用 fetch
  try {
    void fetch('/api/presence', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ visible: false }),
      keepalive: true,
    }).catch(ignore);
  } catch {
    ignore();
  }
}

export function usePresenceBeat(): void {
  useEffect(() => {
    let lastActivity = Date.now();
    let open = false;
    let beatTimer: ReturnType<typeof setInterval> | null = null;
    let idleTimer: ReturnType<typeof setTimeout> | null = null;

    const idle = () => Date.now() - lastActivity >= PRESENCE_IDLE_MS;
    const shouldBeOpen = () => document.visibilityState === 'visible' && !idle() && !automated();

    const clearTimers = () => {
      if (beatTimer !== null) clearInterval(beatTimer);
      if (idleTimer !== null) clearTimeout(idleTimer);
      beatTimer = null;
      idleTimer = null;
    };

    const close = () => {
      clearTimers();
      if (!open) return;
      open = false;
      sendClosed();
    };

    // 不在每次操作时重设：滚轮一类事件一秒能来几十次，到点时再看还差多久
    const scheduleIdle = () => {
      idleTimer = setTimeout(
        () => {
          idleTimer = null;
          if (!open) return;
          if (idle()) close();
          else scheduleIdle();
        },
        Math.max(0, lastActivity + PRESENCE_IDLE_MS - Date.now()),
      );
    };

    const beat = () => {
      if (!shouldBeOpen()) {
        close();
        return;
      }
      sendOpen();
    };

    const evaluate = () => {
      if (!shouldBeOpen()) {
        close();
        return;
      }
      if (open) return;
      open = true;
      sendOpen();
      beatTimer = setInterval(beat, PRESENCE_BEAT_MS);
      scheduleIdle();
    };

    const onActivity = () => {
      lastActivity = Date.now();
      if (!open) evaluate();
    };

    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') lastActivity = Date.now();
      evaluate();
    };

    // 捕获阶段 + 被动监听：内层控件 stopPropagation 也能收得到，且不阻塞滚轮与触摸
    const listenOptions = { capture: true, passive: true } as const;
    for (const type of ACTIVITY_EVENTS) document.addEventListener(type, onActivity, listenOptions);
    document.addEventListener('visibilitychange', onVisibilityChange);
    evaluate();

    return () => {
      for (const type of ACTIVITY_EVENTS) document.removeEventListener(type, onActivity, listenOptions);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      clearTimers();
    };
  }, []);
}
