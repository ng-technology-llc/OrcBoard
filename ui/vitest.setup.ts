import { afterEach, beforeEach, vi } from 'vitest';

// 单元测试默认用同一个「现在」：2026-11-17 16:00 UTC（PST 早上 8 点），离 UTC 零点和 PST 零点都是 8 小时。
// 只假 Date，setTimeout、setInterval 照常是真的；要用真实时间的用例自己调 vi.useRealTimers() 退出。
export const FIXED_NOW = new Date('2026-11-17T16:00:00.000Z');

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date(FIXED_NOW));
});

afterEach(() => {
  vi.useRealTimers();
});
