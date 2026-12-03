/**
 * 待办「已处理」的共享记法（#1508，原在 screens/inbox/useInboxHandled.ts）
 *
 * 待你决定页与工作台共用这一份：同一个存储键、同一条规则。在任一处点「已处理」，另一处也算已处理。
 * 记的是 键 → { 时刻, 特征 }：键与待你决定页的 key 相同（req:<行>、operate:<项目>）；特征是标题加现状，
 * 同一个键下那件事的内容变了（领队换了一条要你动手的事），旧的「已处理」不再盖住新事。
 * 本地存储读写不了（隐私模式、被禁）时退回只在本页有效，页面照常用。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useCallback, useEffect, useRef, useState } from 'react';

export const HANDLED_STORAGE_KEY = 'orcboard:inbox-handled';

/** 「已处理」的一条记录：时刻，加上当时那件事的特征，事情变了（同一键换了内容）就不再算已处理 */
export interface HandledRecord {
  at: string;
  sig: string;
}

/**
 * 一件待办的特征：标题加现状，同一个键下内容变了特征就变。
 * 两边（待你决定页、工作台）取值的口径不同（有的字段带首尾空白），这里统一去空白再拼。
 */
export function handledSig(title: string, now?: string): string {
  return `${title.trim()}\u0000${(now ?? '').trim()}`;
}

/** 键对应的记录若特征一致，返回已处理的时刻，否则 null（内容变了的旧记录不算） */
export function handledAtFor(
  handled: ReadonlyMap<string, HandledRecord>,
  key: string,
  sig: string,
): string | null {
  const rec = handled.get(key);
  return rec && rec.sig === sig ? rec.at : null;
}

function isRecordOf(value: unknown): value is { at: string; sig: string } {
  if (typeof value !== 'object' || value === null) return false;
  return 'at' in value && 'sig' in value && typeof value.at === 'string' && typeof value.sig === 'string';
}

export function readHandled(): Map<string, HandledRecord> {
  const out = new Map<string, HandledRecord>();
  try {
    const raw = window.localStorage.getItem(HANDLED_STORAGE_KEY);
    if (!raw) return out;
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) return out;
    for (const [key, value] of Object.entries(parsed)) {
      if (isRecordOf(value)) out.set(key, { at: value.at, sig: value.sig });
    }
  } catch {
    // 读不了就当没有
  }
  return out;
}

function writeHandled(map: ReadonlyMap<string, HandledRecord>): void {
  try {
    window.localStorage.setItem(HANDLED_STORAGE_KEY, JSON.stringify(Object.fromEntries(map)));
  } catch {
    // 写不了：只在本页有效
  }
}

export interface HandledStore {
  handled: ReadonlyMap<string, HandledRecord>;
  markHandled: (key: string, sig: string) => void;
  undoHandled: (key: string) => void;
}

const sameTabListeners = new Set<(next: ReadonlyMap<string, HandledRecord>) => void>();

function notifySameTab(next: ReadonlyMap<string, HandledRecord>): void {
  for (const listener of sameTabListeners) listener(next);
}

export function useHandledStore(): HandledStore {
  const [handled, setHandled] = useState<ReadonlyMap<string, HandledRecord>>(() => readHandled());
  const handledRef = useRef(handled);

  useEffect(() => {
    handledRef.current = handled;
  }, [handled]);

  const markHandled = useCallback((key: string, sig: string) => {
    const next = new Map(handledRef.current);
    next.set(key, { at: new Date().toISOString(), sig });
    handledRef.current = next;
    writeHandled(next);
    setHandled(next);
    notifySameTab(next);
  }, []);

  const undoHandled = useCallback((key: string) => {
    if (!handledRef.current.has(key)) return;
    const next = new Map(handledRef.current);
    next.delete(key);
    handledRef.current = next;
    writeHandled(next);
    setHandled(next);
    notifySameTab(next);
  }, []);

  // 别的标签页（storage 事件）或同一标签页里的别的画面（例如待你决定页改了、底部导航同步）改了记录，这边跟着变
  useEffect(() => {
    const onSameTab = (next: ReadonlyMap<string, HandledRecord>) => {
      if (handledRef.current === next) return;
      handledRef.current = next;
      setHandled(next);
    };
    const onStorage = (e: StorageEvent) => {
      if (e.key === null || e.key === HANDLED_STORAGE_KEY) {
        const fresh = readHandled();
        handledRef.current = fresh;
        setHandled(fresh);
      }
    };
    sameTabListeners.add(onSameTab);
    window.addEventListener('storage', onStorage);
    return () => {
      sameTabListeners.delete(onSameTab);
      window.removeEventListener('storage', onStorage);
    };
  }, []);

  return { handled, markHandled, undoHandled };
}
