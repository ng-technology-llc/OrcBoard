/**
 * 底下那页的地址（#1192，D-6）
 *
 * 弹层（#resources、#models）叠在原画面上时，地址栏是弹层的地址，原画面要照旧的地址渲染。
 * app/ 的 RouterProvider 用 setPageHash 写入；画面（screens/）用 usePageHash 读取。
 * 画面不许引用 app/，所以这个小仓库放在 ui/ 这一层。
 * 不变式：除 as const 外禁止一切类型断言。
 */

import { useSyncExternalStore } from 'react';

let pageHash = '';
const listeners = new Set<() => void>();

/** 写入底下那页的地址；没变就不通知 */
export function setPageHash(next: string): void {
  if (next === pageHash) return;
  pageHash = next;
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** 底下那页的地址。RouterProvider 还没写入时（第一帧）回退到地址栏。 */
export function usePageHash(): string {
  return useSyncExternalStore(
    subscribe,
    () => pageHash || window.location.hash,
    () => '',
  );
}
