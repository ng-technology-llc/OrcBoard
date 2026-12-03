/**
 * 发件箱块的纯逻辑：哪些条目属于这个领队、一条的状态怎么写、引用和正文怎么拆合。
 * 设计：docs/design/lead-desk.md 暂存与送达。
 * 不变式：除 as const 外没有类型断言；不碰 DOM。
 */

import type { OutboxItem } from '../../../../api/gen/outbox-item';

export type HeldItem = OutboxItem;

/** 正文最长字数（与 compose-hold 契约一致） */
export const HELD_TEXT_MAX = 4000;

/** 已结束、不再显示的状态 */
const HIDDEN_STATUS: readonly HeldItem['status'][] = ['withdrawn', 'abandoned', 'delivered'];

export type HeldAction = 'edit' | 'withdraw' | 'undo' | 'retry' | 'confirm' | 'abandon' | 'putback';

export type HeldTone = 'wait' | 'doing' | 'amber';

export interface HeldStatusView {
  mark: string;
  tone: HeldTone;
  /** 状态词，例如「待送达」「未送达：它在等按键」 */
  word: string;
  /** 状态词后面的补充说明（不确定时的提示） */
  hint: string;
  /** 目标窗格屏幕尾部，不确定时给 Owner 看 */
  tail: string[];
  actions: HeldAction[];
}

interface LeadLike {
  pane?: string | null;
}

/** 这个项目的发件箱里该显示的条目：窗格对得上领队，或项目对得上工作区；已结束的不显示；保持看板给的顺序 */
export function heldItemsOf(lead: LeadLike | null | undefined, ws: string, items: readonly HeldItem[] | null | undefined): HeldItem[] {
  if (!items) return [];
  const pane = lead?.pane ?? '';
  return items.filter((item) => {
    if (HIDDEN_STATUS.includes(item.status)) return false;
    return (pane !== '' && item.pane === pane) || (ws !== '' && item.project === ws);
  });
}

function tailOf(item: HeldItem): string[] {
  return (item.screen_tail ?? []).map((line) => line.trim()).filter((line) => line !== '');
}

/** 一条的状态：记号、状态词、补充说明、可做的动作 */
export function statusViewOf(item: HeldItem): HeldStatusView {
  const tail = tailOf(item);
  switch (item.status) {
    case 'withdraw_window':
      return { mark: '✻', tone: 'doing', word: '发送中', hint: '可撤回', tail: [], actions: ['undo'] };
    case 'held_for_idle':
      return { mark: '○', tone: 'wait', word: '待送达', hint: '', tail: [], actions: ['edit', 'withdraw'] };
    case 'sending':
      return { mark: '✻', tone: 'doing', word: '发送中', hint: '', tail: [], actions: [] };
    case 'pending_retry':
      return { mark: '○', tone: 'wait', word: '待送达', hint: '稍后自动重试', tail: [], actions: [] };
    case 'verifying':
      return { mark: '✻', tone: 'doing', word: '核对中', hint: '', tail: [], actions: [] };
    case 'uncertain':
      return {
        mark: '▲',
        tone: 'amber',
        word: '不确定',
        hint: '这句话可能没送到', // copy-ok: 契约规定的原因文字（docs/design/rules.md 发件箱表）
        tail,
        actions: ['retry', 'confirm', 'abandon'],
      };
    case 'undelivered': {
      const reason = tail.join(' ');
      let word = '未送达：这句话没送到'; // copy-ok: 契约规定的原因文字（docs/design/rules.md 发件箱表）
      if (reason !== '') word = reason.startsWith('未送达') ? reason : `未送达：${reason}`;
      return { mark: '▲', tone: 'amber', word, hint: '', tail: [], actions: ['retry', 'putback', 'abandon'] };
    }
    default:
      return { mark: '–', tone: 'wait', word: '', hint: '', tail: [], actions: [] };
  }
}

export interface QuotedText {
  /** 引用的原文，每行已去掉行首的「> 」；没有引用是空串 */
  quote: string;
  /** 引用之后的话 */
  words: string;
}

/** 发出去的格式：引用的每一行前面加「> 」，空一行，然后是话。拆回引用和话 */
export function splitQuote(text: string): QuotedText {
  const lines = text.split('\n');
  const quoted: string[] = [];
  let i = 0;
  while (i < lines.length && /^>( |$)/.test(lines[i] ?? '')) {
    quoted.push((lines[i] ?? '').replace(/^> ?/, ''));
    i += 1;
  }
  if (quoted.length === 0) return { quote: '', words: text };
  while (i < lines.length && (lines[i] ?? '').trim() === '') i += 1;
  return { quote: quoted.join('\n'), words: lines.slice(i).join('\n') };
}

/** splitQuote 的反向：有引用就按发出去的格式接上 */
export function joinQuote(quote: string, words: string): string {
  if (quote === '') return words;
  const head = quote
    .split('\n')
    .map((line) => (line === '' ? '>' : `> ${line}`))
    .join('\n');
  return `${head}\n\n${words}`;
}

/** 看板上要显示的正文：本页刚保存过的改动在看板追上之前先显示；看板的正文变了就以看板为准 */
export function shownText(item: HeldItem, edited: Record<string, { text: string; base: string }>): string {
  const mine = edited[item.id];
  return mine && mine.base === item.text ? mine.text : item.text;
}
