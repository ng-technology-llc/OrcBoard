/**
 * 本机刚发出的话：发送框发话时记一条，时间线立刻把它显示出来；服务端记录里出现它之后这条就撤下。
 * 只存在内存里：整页重载后只剩服务端的真实记录，不留悬着的未确认状态。
 * 发送框和时间线是两块，经这里说话。不变式：没有类型断言（as const 除外）。
 */

import { useSyncExternalStore } from 'react';
import type { ChatLine } from './chat';

export type SendStatus = 'sending' | 'delivered' | 'failed';

export interface LocalSend {
  id: string;
  pane: string;
  /** 发出去的整段话（带引用时含「> 」行） */
  text: string;
  sentAt: number;
  /** 发话时时间线读到的服务端记录，对账时只看这之后新来的 */
  baseline: ChatLine[];
  status: SendStatus;
  error: string;
}

let sends: LocalSend[] = [];
let version = 0;
let seq = 0;
const listeners = new Set<() => void>();
const serverChat = new Map<string, ChatLine[]>();
const cache = new Map<string, { version: number; list: LocalSend[] }>();
/** 每次主动发话加一：时间线据此跳回最底 */
const sendTicks = new Map<string, number>();

function emit(): void {
  version += 1;
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** 时间线每次读到记录就报一份，发话时拿它当「发话前的样子」 */
export function noteServerChat(pane: string, chat: ChatLine[]): void {
  serverChat.set(pane, chat);
}

export function addLocalSend(pane: string, text: string, now: number = Date.now()): LocalSend {
  seq += 1;
  const item: LocalSend = {
    id: `local-${now}-${seq}`,
    pane,
    text,
    sentAt: now,
    baseline: serverChat.get(pane) ?? [],
    status: 'sending',
    error: '',
  };
  sends = [...sends, item];
  sendTicks.set(pane, (sendTicks.get(pane) ?? 0) + 1);
  emit();
  return item;
}

export function updateLocalSend(id: string, patch: Partial<Pick<LocalSend, 'status' | 'error'>>): void {
  sends = sends.map((s) => (s.id === id ? { ...s, ...patch } : s));
  emit();
}

export function removeLocalSends(ids: readonly string[]): void {
  if (ids.length === 0) return;
  const drop = new Set(ids);
  sends = sends.filter((s) => !drop.has(s.id));
  emit();
}

export function localSendsOf(pane: string): LocalSend[] {
  const hit = cache.get(pane);
  if (hit && hit.version === version) return hit.list;
  const list = sends.filter((s) => s.pane === pane);
  const prev = hit?.list;
  const same = prev !== undefined && prev.length === list.length && prev.every((p, i) => p === list[i]);
  const next = same && prev ? prev : list;
  cache.set(pane, { version, list: next });
  return next;
}

export function useLocalSends(pane: string): LocalSend[] {
  return useSyncExternalStore(subscribe, () => localSendsOf(pane));
}

export function useSendTick(pane: string): number {
  return useSyncExternalStore(subscribe, () => sendTicks.get(pane) ?? 0);
}

export function resetSendStoreForTest(): void {
  sends = [];
  version = 0;
  seq = 0;
  serverChat.clear();
  cache.clear();
  sendTicks.clear();
  emit();
}
