/**
 * 对话时间线的纯逻辑：读到的单聊记录整理成消息、本机刚发的话与服务端记录对账、历史折叠、「以下为新消息」的位置。
 * 不碰 DOM、不碰存储。不变式：没有类型断言（as const 除外）。
 */

import { clock } from '../../../../model/time';
import type { LeadStreamSegment } from '../../../../api/stream';

export interface ChatLine {
  who: string;
  text: string;
  at: string;
  via: string;
  images: number;
  /** 回合序号（#2633，/api/peek 的 chat[].turn）：同一份会话记录里只增不减；不知道时（旧版轮次数据、旧格式）为 null 或没有 */
  turn?: number | null;
}

/** 旧版发给领队时加在开头的话；老记录里还有，显示时去掉（你这一侧永远是你自己的原话） */
const OWNER_CHAT_OPENING = '【看板 · 单聊】'; // copy-ok: 旧记录开头标记，不显示在界面上

export function ownerWords(text: string): string {
  const raw = text.replace(/\r\n?/g, '\n');
  return raw.startsWith(OWNER_CHAT_OPENING) ? raw.slice(OWNER_CHAT_OPENING.length) : raw;
}

/**
 * 值守程序（看板、别的领队）发给领队的提醒（#1647）：对话里收成一行。认法和后台 asks_ledger.py 的
 * BOARD_PREFIXES / _NOTICE 一样，但只收「【看板自动消息】」和「来自…的通知」两种；
 * 「【看板 · 单聊】」等是看板以前给 Owner 自己的话加的开头（act/send.py），不收。
 */
const WATCH_OPENING = '【看板自动消息】'; // copy-ok: 消息开头标记，不显示在界面上
const WATCH_NOTICE = /^来自\s*[^\n：:（(]{1,60}?\s*的通知\s*[（(：:]/;

export function isWatchNote(line: ChatLine): boolean {
  if (line.who !== 'you') return false;
  const opening = line.text.trimStart();
  return opening.startsWith(WATCH_OPENING) || WATCH_NOTICE.test(opening);
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null;
}

/** 只认格式对的记录；who 认 you / lead / agent，其它丢掉 */
export function linesFromPeek(peek: unknown): { lines: ChatLine[]; fromTurns: boolean } {
  if (!isRecord(peek)) return { lines: [], fromTurns: false };
  const out: ChatLine[] = [];
  if (Array.isArray(peek.chat)) {
    for (const raw of peek.chat) {
      if (!isRecord(raw)) continue;
      const who = typeof raw.who === 'string' ? raw.who : '';
      if (who !== 'you' && who !== 'lead' && who !== 'agent') continue; // copy-ok: 数据来源字段值
      out.push({
        who,
        text: typeof raw.text === 'string' ? raw.text : '',
        at: typeof raw.at === 'string' ? raw.at : '',
        via: typeof raw.via === 'string' ? raw.via : '',
        images: typeof raw.images === 'number' ? raw.images : 0,
        turn: typeof raw.turn === 'number' && Number.isInteger(raw.turn) ? raw.turn : null,
      });
    }
  }
  if (out.length > 0) return { lines: out, fromTurns: false };
  // 服务端只回旧版轮次数据：一轮拆成你、领队两条
  if (Array.isArray(peek.turns)) {
    for (const raw of peek.turns) {
      if (!isRecord(raw)) continue;
      const at = typeof raw.at === 'string' ? raw.at : '';
      if (typeof raw.you === 'string' && raw.you.trim()) out.push({ who: 'you', text: raw.you, at, via: 'you', images: 0, turn: null });
      if (typeof raw.agent === 'string' && raw.agent.trim()) out.push({ who: 'lead', text: raw.agent, at, via: 'lead', images: 0, turn: null }); // copy-ok: 数据来源字段值
    }
  }
  return { lines: out, fromTurns: out.length > 0 };
}

export function atMs(at: string | null | undefined): number | null {
  if (!at) return null;
  const t = Date.parse(at);
  return Number.isFinite(t) ? t : null;
}

const sameLine = (a: ChatLine, b: ChatLine): boolean => a.who === b.who && a.text === b.text && a.at === b.at;

/**
 * 当前记录比发话时读到的那份多出来的部分。记录可能因窗口满额而整体往前滑：
 * 取最小的 k，使发话时那份去掉前 k 条后是当前记录的开头，k 之后多出的就是新来的。
 */
export function appendedSince(baseline: readonly ChatLine[], current: readonly ChatLine[]): ChatLine[] {
  for (let k = 0; k <= baseline.length; k++) {
    const rest = baseline.length - k;
    if (rest > current.length) continue;
    let same = true;
    for (let i = 0; i < rest; i++) {
      const a = baseline[k + i];
      const b = current[i];
      if (!a || !b || !sameLine(a, b)) {
        same = false;
        break;
      }
    }
    if (same) return current.slice(rest);
  }
  return current.slice();
}

const squash = (s: string): string => s.replace(/\s+/g, '');

/** 服务端把很长的话首尾裁成「…中间…」时也认作同一条 */
export function sameWords(sent: string, server: string): boolean {
  const a = squash(ownerWords(sent));
  const b = squash(ownerWords(server));
  if (!a || !b) return false;
  if (a === b) return true;
  const core = b.replace(/^…+/, '').replace(/…+$/, '');
  return core.length >= 8 && core !== b && a.includes(core);
}

export interface PendingMatch {
  id: string;
  text: string;
  baseline: readonly ChatLine[];
}

/** 每条本机发出的话在当前记录里找自己：新来的部分里第一条没被占用的、字相同的你的话 */
export function resolveSends(sends: readonly PendingMatch[], current: readonly ChatLine[]): string[] {
  const taken = new Set<number>();
  const resolved: string[] = [];
  for (const send of sends) {
    const appended = appendedSince(send.baseline, current);
    const offset = current.length - appended.length;
    for (let i = 0; i < appended.length; i++) {
      const line = appended[i];
      if (!line || line.who !== 'you' || taken.has(offset + i)) continue;
      if (sameWords(send.text, line.text)) {
        taken.add(offset + i);
        resolved.push(send.id);
        break;
      }
    }
  }
  return resolved;
}

/** 历史折叠：多于 4 条时只露最后 2 条，其余收进「更早的 N 条」 */
export const FOLD_MIN_TOTAL = 5;
export const FOLD_TAIL = 2;

export function earlierCount(total: number, fromTurns: boolean): number {
  if (fromTurns || total < FOLD_MIN_TOTAL) return 0;
  return total - FOLD_TAIL;
}

export interface DividerPlan {
  /** 分割线放在第几条记录之前（下标按整条记录算）；null 表示不画 */
  index: number | null;
}

/**
 * 「以下为新消息」：上次看到的时刻之后的第一条领队消息之前。
 * 第一次打开（本机没有记录）不画。
 */
export function planDivider(lines: readonly ChatLine[], since: number | null): DividerPlan {
  if (since === null) return { index: null };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (!line || line.who === 'you') continue;
    const t = atMs(line.at);
    if (t !== null && t > since) return { index: i };
  }
  return { index: null };
}

export function latestAt(lines: readonly ChatLine[]): number | null {
  let max: number | null = null;
  for (const line of lines) {
    const t = atMs(line.at);
    if (t !== null && (max === null || t > max)) max = t;
  }
  return max;
}

export function formatTime(ms: number | null, now: number = Date.now()): string {
  return clock(ms, now);
}

/**
 * 这段已被单聊记录里的正式领队消息换下（#2592、#2633 第 2 版）：单聊记录里有一条 who 是 lead、turn 等于这段 chat_turn、
 * 去掉空白后以这段文字开头的消息。同一回合里文字相同的几段按先后一一对应：streams（这个窗格的段，按 started_at 排）里
 * 这一回合的段从早到晚，各认领这一回合里最早一条还没被认领、以它的文字开头的领队消息，这段认领到了就是被换下。
 * chat_turn 是 null（看板还没读到会话记录）时不换下。不比时刻、不看「最后一条是谁」、不用页面记忆。
 */
export function streamReplaced(segment: LeadStreamSegment, lines: readonly ChatLine[], streams: readonly LeadStreamSegment[]): boolean {
  const turn = segment.chat_turn;
  if (typeof turn !== 'number' || squash(segment.text) === '') return false;
  const own = lines.filter((line) => line.who === 'lead' && line.turn === turn); // copy-ok: 数据来源字段值
  const taken = new Set<number>();
  const order = streams.some((s) => s.id === segment.id) ? streams : [...streams, segment];
  for (const s of order) {
    if (s.chat_turn !== turn) continue;
    const head = squash(s.text);
    if (!head) continue;
    const i = own.findIndex((line, k) => !taken.has(k) && squash(line.text).startsWith(head));
    if (s.id === segment.id) return i !== -1;
    if (i !== -1) taken.add(i);
  }
  return false;
}
