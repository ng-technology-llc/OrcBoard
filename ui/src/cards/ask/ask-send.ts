/**
 * 答题卡的发送：接口调用与撤回窗口的本地暂存
 *
 * • 点一次恰好一个 POST；回包里有后台给的截止时刻就用它，没有才按 5 秒估算。
 * • 暂存存在 localStorage，刷新后撤回窗口还在、倒计时接着走。
 * 不变式：没有类型断言（as const 除外）。
 */

import { postJSON } from '../../api/client';
import { readStorage, writeStorage, removeStorage } from '../../api/storage';
import { parseDate } from '../../model/time';
import { isObj } from './ask-model';

export const WITHDRAW_WINDOW_MS = 5000;
/** 撤回窗口暂存的本地键（只属于答题卡，不进共用的键名表） */
const PENDING_KEY = 'orcboard.ask-pending.v1';
/** 暂存记录超过这个时长就当作过期丢掉 */
const PENDING_TTL_MS = 60 * 60 * 1000;

export type SendKind = 'answer' | 'dialog' | 'dismiss' | 'restore' | 'nudge';

export interface SendRecord {
  kind: SendKind;
  /** 回答的字：显示在「已回答「…」」里 */
  label: string;
  /** 随选项一起发出的补充 */
  supplement: string;
  /** 重新回答（覆盖旧回答） */
  replace: boolean;
  /** 页面生成的条目编号：同一编号重复提交只算一次，撤回时按它认 */
  itemId: string;
  at: number;
  /** 撤回窗口截止（毫秒时刻） */
  deadline: number;
}

export interface Receipt {
  deadline: number | null;
}

/** 从回包里读后台给的截止时刻；读不出来返回 null */
export function readReceipt(body: unknown): Receipt {
  if (!isObj(body)) return { deadline: null };
  const raw = body.deadline ?? body.withdraw_until ?? body.window_until;
  const date = parseDate(typeof raw === 'string' || typeof raw === 'number' ? raw : null);
  return { deadline: date ? date.getTime() : null };
}

/** 「不回答」「恢复」的回包（契约 actions/answer-dismiss）：这次有没有给领队发话，发了是哪句、撤回到几时 */
export interface DismissReceipt extends Receipt {
  toldLead: boolean;
  text: string | null;
}

export function readDismissReceipt(body: unknown): DismissReceipt {
  const { deadline } = readReceipt(body);
  if (!isObj(body)) return { deadline, toldLead: false, text: null };
  return {
    deadline,
    toldLead: body.told_lead === true,
    text: typeof body.text === 'string' && body.text.trim() ? body.text : null,
  };
}

/**
 * 「恢复」的回包变成卡顶那一行的记录并暂存：后台说这次没给领队发话就返回 null，卡上不写「已告诉领队」。
 * 那句话只由后台生成（#1817），记录里存的是回包里的原文。
 */
export function toldRestoreRecord(key: string, body: unknown, at: number): SendRecord | null {
  const receipt = readDismissReceipt(body);
  if (!receipt.toldLead) return null;
  const rec = makeRecord('restore', key, { label: receipt.text ?? '' }, at);
  const told = receipt.deadline === null ? rec : { ...rec, deadline: receipt.deadline };
  savePending(key, told);
  return told;
}

export function newItemId(key: string, at: number): string {
  return `${key}@${at}`;
}

export function makeRecord(
  kind: SendKind,
  key: string,
  fields: { label: string; supplement?: string; replace?: boolean },
  now: number,
): SendRecord {
  return {
    kind,
    label: fields.label,
    supplement: fields.supplement ?? '',
    replace: fields.replace === true,
    itemId: newItemId(key, now),
    at: now,
    deadline: kind === 'dialog' ? now : now + WITHDRAW_WINDOW_MS,
  };
}

// ── 接口 ──────────────────────────────────────────────

export interface AnswerBody {
  pane: string;
  ask_id: string;
  /** 页面生成的条目编号：同一编号重复提交只算一次，撤回按它认 */
  item_id: string;
  option?: number;
  text?: string;
  replace?: boolean;
}

export function postAnswer(body: AnswerBody): Promise<unknown> {
  return postJSON<unknown>('/api/answer', body);
}

export function postAnswerDialog(body: { pane: string; tool_id: string; option: number; item_id: string }): Promise<unknown> {
  return postJSON<unknown>('/api/answer-dialog', body);
}

/** 钩子题交出答案（契约 actions/answer-dialog 的 answers）：只带答了的题，题目原文作键 */
export function postAnswerHook(body: { pane: string; tool_id: string; answers: Record<string, string>; item_id: string }): Promise<unknown> {
  return postJSON<unknown>('/api/answer-dialog', body);
}

/** 钩子题不答（契约 actions/answer-dialog 的 decline）：chat 改用对话答复，skip 直接跳过 */
export function postDeclineHook(body: { pane: string; tool_id: string; decline: 'chat' | 'skip'; item_id: string }): Promise<unknown> {
  return postJSON<unknown>('/api/answer-dialog', body);
}

export function postReply(body: { pane: string; text: string; item_id: string }): Promise<unknown> {
  return postJSON<unknown>('/api/reply', body);
}

/** 不回答让领队定 / 恢复（契约 actions/answer-dismiss：undo 为 true 即恢复） */
export function postDismiss(body: { pane: string; ask_id: string; undo?: boolean }): Promise<unknown> {
  return postJSON<unknown>('/api/answer-dismiss', body);
}

/**
 * 聚焦提问的领队窗格（契约 actions/focus，旧页面的写法）：只切换终端，不往窗格里发字。
 * 「打开终端」用它。
 */
export function postFocus(body: { pane: string }): Promise<unknown> {
  return postJSON<unknown>('/api/focus', body);
}

/** 撤回窗口内撤回一条答案或按键（契约 actions/compose-undo；过了窗口回 409） */
export function postUndo(body: { id: string }): Promise<unknown> {
  return postJSON<unknown>('/api/compose/undo', body);
}

/** 暂存条上撤回一条还没送达的话（答案、不回答、恢复、催促都走它） */
export function postWithdraw(body: { pane: string; id: string }): Promise<unknown> {
  return postJSON<unknown>('/api/compose/hold', { pane: body.pane, op: 'withdraw', id: body.id });
}

/**
 * 撤回：先直接撤；后台说没有这条（发出的请求还在路上）就等发出请求有了结果再撤一次。
 * 两次都被拒才算没撤成。
 */
export function withdrawItem(
  body: { pane: string; id: string },
  inflight: Promise<void> | null,
  via: 'undo' | 'hold' = 'hold',
): Promise<unknown> {
  const call = (): Promise<unknown> => (via === 'undo' ? postUndo({ id: body.id }) : postWithdraw(body));
  return call().catch((err: unknown) => {
    if (!inflight) throw err;
    return inflight.then(call);
  });
}

export function postTidy(body: { pane: string; items: string[] }): Promise<unknown> {
  return postJSON<unknown>('/api/compose/tidy', body);
}

/** 贴图（契约 actions/paste-image：入参只有 data） */
export function postPasteImage(body: { data: string }): Promise<unknown> {
  return postJSON<unknown>('/api/paste-image', body);
}

/** 整理接口回包里的整理稿；没有时返回 null */
export function readTidyText(body: unknown): string | null {
  if (!isObj(body)) return null;
  return typeof body.text === 'string' && body.text.trim() ? body.text : null;
}

/** 贴图接口回包里的图片路径；没有时返回 null */
export function readImagePath(body: unknown): string | null {
  if (!isObj(body)) return null;
  return typeof body.path === 'string' && body.path.trim() ? body.path : null;
}

// ── 暂存（刷新后撤回窗口还在） ───────────────────────────

function isKind(val: unknown): val is SendKind {
  return val === 'answer' || val === 'dialog' || val === 'dismiss' || val === 'restore' || val === 'nudge';
}

function readRecord(val: unknown): SendRecord | null {
  if (!isObj(val)) return null;
  const { kind, label, supplement, replace, itemId, at, deadline } = val;
  if (!isKind(kind) || typeof label !== 'string' || typeof itemId !== 'string') return null;
  if (typeof at !== 'number' || typeof deadline !== 'number') return null;
  return {
    kind,
    label,
    supplement: typeof supplement === 'string' ? supplement : '',
    replace: replace === true,
    itemId,
    at,
    deadline,
  };
}

function readStore(): Record<string, SendRecord> {
  const raw = readStorage(PENDING_KEY);
  if (!raw) return {};
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!isObj(parsed)) return {};
    const out: Record<string, SendRecord> = {};
    for (const [key, val] of Object.entries(parsed)) {
      const rec = readRecord(val);
      if (rec) out[key] = rec;
    }
    return out;
  } catch {
    return {};
  }
}

function writeStore(store: Record<string, SendRecord>): void {
  if (Object.keys(store).length === 0) {
    removeStorage(PENDING_KEY);
  } else {
    writeStorage(PENDING_KEY, JSON.stringify(store));
  }
}

function slot(key: string, kind: SendKind): string {
  return `${key}#${kind === 'nudge' ? 'nudge' : 'main'}`;
}

export function loadPending(key: string, kind: 'main' | 'nudge', now: number): SendRecord | null {
  const store = readStore();
  const rec = store[`${key}#${kind}`];
  if (!rec) return null;
  if (now - rec.at > PENDING_TTL_MS) return null;
  return rec;
}

export function savePending(key: string, rec: SendRecord): void {
  const store = readStore();
  store[slot(key, rec.kind)] = rec;
  writeStore(store);
}

export function clearPending(key: string, kind: 'main' | 'nudge'): void {
  const store = readStore();
  if (store[`${key}#${kind}`] === undefined) return;
  delete store[`${key}#${kind}`];
  writeStore(store);
}
