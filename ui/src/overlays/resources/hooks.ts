/**
 * 存储清理画面用的几个小钩子：秒表、远程判断、断线那一句。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useEffect, useState } from 'react';
import { isRecord } from './resourcesModel';

/** 每秒走一次的当前时间（毫秒）；active 为假时不走 */
export function useNow(active: boolean): number {
  const [now, setNow] = useState<number>(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const timer = setInterval(() => {
      setNow(Date.now());
    }, 1000);
    return () => {
      clearInterval(timer);
    };
  }, [active]);
  return now;
}

/** 远程访问：回包根上的 remote，或 access.remote */
export function isRemoteBoard(board: unknown): boolean {
  if (!isRecord(board)) return false;
  if (board.remote === true) return true;
  return isRecord(board.access) && board.access.remote === true;
}

/**
 * 断线时外壳横幅写的那一句（「无法连接看板服务 · 以下为 HH:MM:SS 的旧数据」）。
 * 时刻由外壳记着，画面读它的横幅，横幅和这里就是同一句；没横幅时返回空。
 */
export function useBannerLine(disconnected: boolean): string {
  const [line, setLine] = useState('');
  useEffect(() => {
    if (!disconnected) {
      setLine('');
      return;
    }
    const read = (): void => {
      const el = document.querySelector('[data-banner="disconnected"]');
      setLine((el?.textContent ?? '').trim());
    };
    read();
    const timer = setInterval(read, 500);
    return () => {
      clearInterval(timer);
    };
  }, [disconnected]);
  return line;
}
