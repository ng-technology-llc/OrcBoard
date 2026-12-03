/**
 * 领队回复的整理视图：从回复正文里读出标签、结论、要点、表格里的事实和待回答的问题。
 * 领队写回复的约定不变（标签写在第一行），页面只换显示的词。纯函数。不变式：没有类型断言（as const 除外）。
 */

export type ReplyTag = '无需回复' | '待你回复' | '';

export interface ReplyPoint {
  /** 粗体小标题；要点没有粗体小标题时是空串 */
  heading: string;
  /** 小标题之后的正文（Markdown）；没有小标题时是整条要点 */
  body: string;
  line: number;
}

export interface ReplyNested {
  text: string;
  index: number;
}

export interface ReplyFact {
  label: string;
  value: string;
}

export interface ReplyShape {
  tag: ReplyTag;
  conclusion: string;
  points: ReplyPoint[];
  nested: ReplyNested[];
  facts: ReplyFact[];
  pending: string;
  /** 没有固定格式要点：直接完整显示 Markdown，不出现「查看原文」 */
  plainReply: boolean;
  canExpand: boolean;
}

const FACT_LABELS = new Set(['要定什么', '建议', '好处', '坏处']);

/** 去掉 Markdown 记号，用作单行省略时的完整文字 */
export function plainText(text: string): string {
  return text
    .replace(/!?\[([^\]]*)\]\([^)]+\)/g, '$1')
    .replace(/[*_`~]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

function tableFacts(text: string): ReplyFact[] {
  const lines = text.replace(/\r\n?/g, '\n').split('\n');
  const start = lines.findIndex((line) => /^\s*\|/.test(line));
  if (start < 0) return [];
  const block: string[] = [];
  for (let i = start; i < lines.length; i++) {
    const line = lines[i] ?? '';
    if (!/^\s*\|/.test(line)) break;
    block.push(line);
  }
  const cells = (line: string): string[] =>
    line
      .trim()
      .replace(/^\|/, '')
      .replace(/\|$/, '')
      .split('|')
      .map((cell) => cell.trim());
  const delimiter = /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/;
  const headerIndex = block.findIndex((_, index) => index < block.length - 1 && delimiter.test(block[index + 1] ?? ''));
  if (headerIndex < 0) return [];
  const headers = cells(block[headerIndex] ?? '');
  const rows = block.slice(headerIndex + 2).map(cells);
  if (headers.filter((h) => FACT_LABELS.has(h)).length >= 2) {
    const row = rows[0] ?? [];
    return headers
      .map((header, index) => ({ label: header, value: row[index] ?? '' }))
      .filter((fact) => FACT_LABELS.has(fact.label) && fact.value);
  }
  const vertical: ReplyFact[] = rows.map((row, index) => ({
    label: row[0] ?? '',
    value: headers.length === 2 ? (row[1] ?? '') : (rows[index + 1]?.[0] ?? ''),
  }));
  if (headers[0] === '要定什么' && headers[1]) vertical.unshift({ label: headers[0], value: headers[1] });
  return vertical.filter((fact) => FACT_LABELS.has(fact.label) && fact.value);
}

const NO_REPLY = /^(?:(?:只是)?告诉你[，,]\s*不用回|无需回复|不用回)[。.：:]?\s*(.*)$/;
const NEEDS_REPLY = /^(?:需要你回|要你回|待你回复)\s*[：:]\s*(.*)$/;
const PENDING_HEAD = /^待(?:你)?回答\s*[：:]\s*(.*)$/;

const isTopLevel = (line: string): boolean => /^\s*(?:[-*+]|\d+[.)])\s+/.test(line) && (/^\s*/.exec(line)?.[0] ?? '').length === 0;

export function replyShape(reply: string): ReplyShape {
  const lines = reply.replace(/\r\n?/g, '\n').split('\n');
  const nonEmpty = lines.map((text, index) => ({ text: text.trim(), index })).filter((item) => item.text);
  const first = nonEmpty[0] ?? null;
  let tag: ReplyTag = '';
  let conclusion = '';
  if (first) {
    const noReply = NO_REPLY.exec(first.text);
    const needsReply = NEEDS_REPLY.exec(first.text);
    if (noReply) {
      tag = '无需回复';
      conclusion = (noReply[1] ?? '').trim();
    } else if (needsReply) {
      tag = '待你回复';
      conclusion = (needsReply[1] ?? '').trim();
    } else {
      conclusion = first.text;
    }
    if (!conclusion) conclusion = nonEmpty.find((item) => item.index > first.index)?.text ?? '';
  }

  const bulletItems: ReplyNested[] = [];
  lines.forEach((line, index) => {
    const m = /^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$/.exec(line);
    const text = m?.[1]?.trim() ?? '';
    if (text) bulletItems.push({ text, index });
  });

  const pendingHeader = nonEmpty.find((item) => PENDING_HEAD.test(item.text));
  const contentEnd = pendingHeader?.index ?? lines.length;
  const points: ReplyPoint[] = [];
  const pointLines = new Set<number>();
  const topBullets = bulletItems.filter((item) => item.index < contentEnd && isTopLevel(lines[item.index] ?? ''));
  // 有标签或有粗体小标题的回复才按要点整理；没标签、没小标题的列表就是普通正文，完整显示
  const structured = tag !== '' || topBullets.some((item) => /^\*\*(.+?)\*\*/.test(item.text));
  for (const item of structured ? topBullets : []) {
    const bold = /^\*\*(.+?)\*\*\s*(.*)$/.exec(item.text);
    points.push(
      bold
        ? { heading: (bold[1] ?? '').trim(), body: (bold[2] ?? '').trim(), line: item.index }
        : { heading: '', body: item.text, line: item.index },
    );
    pointLines.add(item.index);
  }
  const nested = bulletItems.filter((item) => item.index < contentEnd && !pointLines.has(item.index) && !isTopLevel(lines[item.index] ?? ''));
  const facts = tableFacts(reply);

  let pending = '';
  if (pendingHeader) {
    const head = PENDING_HEAD.exec(pendingHeader.text);
    const rest = lines.slice(pendingHeader.index + 1).join('\n').trim();
    pending = [head?.[1]?.trim() ?? '', rest].filter(Boolean).join('\n');
  }
  const plainReply = points.length === 0 && facts.length === 0 && !pending;
  return { tag, conclusion, points, nested, facts, pending, plainReply, canExpand: !plainReply && reply.trim() !== '' };
}
