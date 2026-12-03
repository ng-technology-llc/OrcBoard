/**
 * 首页「上次查看时刻」追踪器
 *
 * 规范：按浏览器记 localStorage 的 orcboard.homeSeen（键名由 docs/design/home.md 定义）。
 * 离开首页、或在后台挂起超过 5 分钟，回来时从离开的一刻算起；少于 5 分钟不重置。
 * 不变式：没有类型断言（as const 除外）。
 */

export const HOME_SEEN_KEY = 'orcboard.homeSeen';
export const HOME_AWAY_MS = 5 * 60 * 1000;
// 页面在前台时，每 30 秒把此刻记进存储（#1499；设计见 docs/design/home.md）
export const HOME_SEEN_BEAT_MS = 30 * 1000;

interface SeenState {
  active: boolean;
  since: number | null;
  hiddenAt: number;
}

const seenState: SeenState = {
  active: false,
  since: null,
  hiddenAt: 0,
};

export function readSeenFromStorage(): number | null {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return null;
    const raw = window.localStorage.getItem(HOME_SEEN_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (typeof parsed === 'object' && parsed !== null && typeof parsed.at === 'number' && Number.isFinite(parsed.at)) {
      return parsed.at;
    }
  } catch {
    return null;
  }
  return null;
}

export function writeSeenToStorage(timeMs: number): void {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return;
    window.localStorage.setItem(HOME_SEEN_KEY, JSON.stringify({ at: timeMs }));
  } catch {
    // 忽略 localStorage 写入错误
  }
}

export function getSinceMs(doneSinceFloor?: string | null): number {
  if (!seenState.active) {
    seenState.active = true;
    seenState.since = readSeenFromStorage();
  }
  const now = Date.now();
  writeSeenToStorage(now);

  if (seenState.since !== null) {
    return seenState.since;
  }

  if (doneSinceFloor) {
    const t = Date.parse(doneSinceFloor);
    if (Number.isFinite(t)) return t;
  }

  // 兜底：最近一天
  return now - 24 * 60 * 60 * 1000;
}

export function resetSeenOnLeave(): void {
  const now = Date.now();
  writeSeenToStorage(now);
  seenState.active = false;
  seenState.since = now;
}

export function onVisibilityChange(hidden: boolean): boolean {
  const now = Date.now();
  if (hidden) {
    seenState.hiddenAt = now;
    writeSeenToStorage(now);
    return false;
  }
  let reset = false;
  if (seenState.hiddenAt > 0 && now - seenState.hiddenAt > HOME_AWAY_MS) {
    seenState.since = seenState.hiddenAt;
    writeSeenToStorage(seenState.hiddenAt);
    reset = true;
  }
  seenState.hiddenAt = 0;
  return reset;
}

/**
 * 首页在前台时每 30 秒记一次此刻到存储；后台不记。只写存储，不改当前显示（显示在离开以后才更新）。
 * 返回停止函数，首页卸载时调用，清掉定时器。
 */
export function startSeenBeat(): () => void {
  const timer = setInterval(() => {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
    writeSeenToStorage(Date.now());
  }, HOME_SEEN_BEAT_MS);
  return () => clearInterval(timer);
}
