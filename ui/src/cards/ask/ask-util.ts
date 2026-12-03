/**
 * 答题卡的小工具：失败提示、截短、编号、截止时刻重排
 * 不变式：没有类型断言（as const 除外）。
 */

import { useEffect, useState } from 'react';
import { ApiError } from '../../api/client';
import { friendlyError } from './ask-model';

export const SEND_FAILED = '未能发送，可重新选择后再试';
/** 请求没连上看板服务（浏览器的 fetch 抛 TypeError：Failed to fetch、Load failed 等），文字照 copy.md 1.12 */
export const NETWORK_FAILED = '无法连接看板服务';

const HAS_CJK = /[㐀-鿿]/;

export function clip(text: string, max = 18): string {
  const one = text.replace(/\s+/g, ' ').trim();
  return one.length > max ? `${one.slice(0, max)}…` : one;
}

export function errorText(err: unknown): string {
  if (err instanceof ApiError) return friendlyError(err.message, SEND_FAILED);
  // #1769：浏览器自己的英文报错（Failed to fetch 之类）不原样写到卡上
  if (err instanceof TypeError) return NETWORK_FAILED;
  if (err instanceof Error) return HAS_CJK.test(err.message) ? friendlyError(err.message, SEND_FAILED) : SEND_FAILED;
  return SEND_FAILED;
}

/** 发送失败算「未送达」：没连上、超时或后台出错；后台明确拒绝（4xx）的不算，重发也没用 */
export function isUndelivered(err: unknown): boolean {
  return !(err instanceof ApiError && err.status >= 400 && err.status < 500);
}

/**
 * 触屏（粗指针）：设计 2.3 里「打开终端」这类次要动作在触屏上不显示。
 * 判据和页头「打开终端」的 CSS（`@media (pointer: coarse)`）一致。
 */
export function isTouchPointer(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
  return window.matchMedia('(pointer: coarse)').matches;
}

export function safeId(key: string): string {
  return `ask-write-${key.replace(/[^A-Za-z0-9_-]/g, '-')}`;
}

/** 到了某个截止时刻就重排一次，让「发送中」「撤回」按后台的时刻收起 */
export function useDeadlineTick(deadlines: ReadonlyArray<number | null>): void {
  const [, bump] = useState(0);
  const signature = deadlines.map((d) => d ?? 0).join(',');
  useEffect(() => {
    const now = Date.now();
    const future = deadlines.filter((d): d is number => d !== null && d > now);
    if (future.length === 0) return;
    const next = Math.min(...future);
    const timer = setTimeout(() => bump((n) => n + 1), Math.max(0, next - now) + 30);
    return () => clearTimeout(timer);
  }, [signature]);
}
