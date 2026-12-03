/**
 * 异常条目旁的「转给领队」和「看板已自动通知」两件事，取法照旧页面（static/js/lead-page.js，#479、#491）：
 * 后台只给异常的一句话（lead.health.problems）和自动通知的记录（lead.health.auto_notify），
 * 按钮上的固定话、没法转给领队时的提示、通知旁的小字，都由这一句话和记录在页面这边算出来。
 */

import { clock } from '../../../../model/time';

/** 「转给领队」：每类异常一句固定的话，按钮只把它填进输入框，由 Owner 自己按发送。句子按 lead_health.py 里 problems 的写法匹配。 */
const LEAD_ASKS: readonly { match: RegExp; text: string }[] = [
  { match: /^看守没在跑，但还有在途工作/, text: '看守没在跑，但还有在途工作。请检查并重新启动看守，然后告诉我结果。' }, // copy-ok: 发给领队的话（#479 原文）
  { match: /^看守报了问题后停了/, text: '看守报了问题后停了。请查看看守报的问题，处理后告诉我结果。' }, // copy-ok: 发给领队的话
  { match: /^交接文件早于最近的派单／合并/, text: 'HANDOFF.md 早于最近的派单或合并。接班前请更新交接文件，写清现在的状态，然后告诉我结果。' }, // copy-ok: 发给领队的话
  { match: /^HANDOFF\.md 读不了/, text: 'HANDOFF.md 读不了。请检查这个文件能不能正常读取，修好后告诉我结果。' }, // copy-ok: 发给领队的话
  { match: /^接力停了/, text: '有接力停了，单还没合入。请检查这些接力，把停下的接着做下去，然后告诉我结果。' }, // copy-ok: 发给领队的话
  { match: /^questions\.json 读不了/, text: 'questions.json 读不了。请检查这个文件，修好后告诉我结果。' }, // copy-ok: 发给领队的话
  { match: /^questions\.json 是上一任领队留下的/, text: 'questions.json 还是上一任领队留下的。请更新成你现在的题目，然后告诉我结果。' }, // copy-ok: 发给领队的话
  { match: /^有 \d+ 道题在等你，但没有 questions\.json/, text: '有题在等我的回答，但没有 questions.json。请补上这个文件，然后告诉我结果。' }, // copy-ok: 发给领队的话
  { match: /^requests\.json 读不了/, text: 'requests.json 读不了。请检查这个文件，修好后告诉我结果。' }, // copy-ok: 发给领队的话
  { match: /^requests\.json 是上一任领队留下的/, text: 'requests.json 还是上一任领队留下的。请更新成你现在的记录，然后告诉我结果。' }, // copy-ok: 发给领队的话
];

/** 领队自己处理不了的（座位对不上、窗格没了）：没有按钮，只写一句该怎么办 */
const LEAD_NO_ASK: readonly { match: RegExp; hint: string }[] = [
  { match: /^领队的窗格已经不在了/, hint: '这位领队的窗口已经不在，需要重新启动一位领队。' },
  { match: /^座位已被别的会话接走/, hint: '这个座位已被别的会话接管，需要在终端里确认哪一位是现在的领队。' },
  { match: /^座位文件 seat\.json 不存在/, hint: '座位文件不存在，这位领队自己补不上，需要重新启动一位领队。' },
  { match: /^seat\.json 读不了/, hint: '座位文件无法读取，这位领队自己处理不了，需要检查这个文件或重新启动一位领队。' },
];

export interface AskOf {
  /** 填进发话框的固定话；没有就是不给按钮 */
  text: string | null;
  /** 没按钮时的一句话提示 */
  hint: string | null;
}

/** 一句异常对应的处理方式：能转给领队（给固定话）、不能（给提示）、都不是（什么也不给） */
export function askOf(problem: string): AskOf {
  const ask = LEAD_ASKS.find((a) => a.match.test(problem));
  if (ask) return { text: ask.text, hint: null };
  const noAsk = LEAD_NO_ASK.find((a) => a.match.test(problem));
  return { text: null, hint: noAsk?.hint ?? null };
}

/** 后台一条自动通知记录（lead.health.auto_notify 的一项） */
export interface AutoNotice {
  kind?: string;
  state: string;
  at?: number | null;
}

/** 异常句子属于哪一类自动通知：以「看守」开头是看守，以「接力」开头是接力 */
const AUTO_NOTICE_KIND: readonly (readonly [string, string])[] = [
  ['看守', 'watchdog'],
  ['接力', 'relays'],
];

/** 这一句异常旁边的自动通知小字；没有对应记录或记录不认识就是空串 */
export function noticeOf(problem: string, notices: readonly AutoNotice[] | undefined): string {
  const kind = AUTO_NOTICE_KIND.find(([prefix]) => problem.startsWith(prefix))?.[1];
  const notice = (notices ?? []).find((n) => n.kind === kind);
  if (!notice) return '';
  if (notice.state === 'sent') {
    return typeof notice.at === 'number' ? `看板已于 ${clock(notice.at * 1000)} 自动通知领队` : '';
  }
  if (notice.state === 'throttled') return '30 分钟内已通知过，未重复发送';
  if (notice.state === 'failed') return '自动通知未能送达';
  return '';
}
