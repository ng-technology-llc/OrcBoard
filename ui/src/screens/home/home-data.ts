/**
 * 首页待办、提问与异常数据提取纯函数模块
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { unhandledAnomaliesOf, projectActionEntries, isGlanceProject } from '../../model/counts';
import type { ProjectActionEntry } from '../../model/counts';
import type {
  HomeQuestionItem,
  HomeActionItem,
  HomeDoneItem,
  HomeAnomalyItem,
  HomeLeadReplyItem,
  HomeBoardInput,
} from './home-types';
import {
  homePlain,
  homeBare,
  getProjectName,
  extractProjects,
} from './home-utils';

function isRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null;
}

/**
 * 提取首页所有提问项（按等待时间从早到晚排序）
 */
export function getHomeQuestionItems(
  board: HomeBoardInput | null | undefined,
  deferredKeys?: Set<string>,
): HomeQuestionItem[] {
  const projects = extractProjects(board);
  if (projects.length === 0) return [];
  const items: HomeQuestionItem[] = [];

  for (const p of projects) {
    if (!p || !p.lead || !isRecord(p.lead)) continue;
    const pane = p.lead.pane || '';
    const projName = getProjectName(p);

    // 1. 对话框题
    const dialog = isRecord(p.lead.dialog) ? p.lead.dialog : undefined;
    if (dialog && typeof dialog.question === 'string' && dialog.question.trim()) {
      const toolId = typeof dialog.tool_id === 'string' ? dialog.tool_id : 'dialog';
      const key = `dialog:${pane}:${toolId}`;
      items.push({
        key,
        projectId: p.id,
        projectName: projName,
        pane,
        fromAt: null,
        title: homePlain(dialog.question),
        dialog,
      });
    }

    // 2. 领队报告里的待答提问
    const report = isRecord(p.lead.report) ? p.lead.report : undefined;
    const askList = Array.isArray(report?.asks) ? report?.asks : [];
    for (const askItem of askList) {
      if (!isRecord(askItem)) continue;
      // 已回答、待领队确认的题不计待答（B-part-answer-118），它在「已回答待确认」里显示
      if (askItem.answered || askItem.awaiting_confirm === true || askItem.dismissed) continue;
      const qText = typeof askItem.question === 'string' ? askItem.question : '';
      if (!qText.trim()) continue;

      const askId = String(askItem.ask_id || askItem.card_key || qText);
      const key = `ask:${pane}:${askId}`;
      const fromAt = typeof askItem.from_at === 'string' ? askItem.from_at : null;

      items.push({
        key,
        projectId: p.id,
        projectName: projName,
        pane,
        fromAt,
        title: homePlain(qText),
        ask: askItem,
      });
    }
  }

  const parseTime = (iso: string | null) => {
    if (!iso) return Number.MAX_SAFE_INTEGER;
    const t = Date.parse(iso);
    return Number.isFinite(t) ? t : Number.MAX_SAFE_INTEGER;
  };

  return items.sort((a, b) => {
    const aDef = deferredKeys?.has(a.key) ? 1 : 0;
    const bDef = deferredKeys?.has(b.key) ? 1 : 0;
    if (aDef !== bDef) return aDef - bDef;
    const tDiff = parseTime(a.fromAt) - parseTime(b.fromAt);
    if (tDiff !== 0) return tDiff;
    return a.key.localeCompare(b.key);
  });
}

/**
 * 提取首页所有待你操作项（排除本次会话已处理的项）。
 * 三种来源全部算：你交代的事里 waiting_owner 的行、领队的「操作」要求、发件箱里不确定或未送达的对话。
 * 枚举与条数都取自 model/counts 的 projectActionEntries（与 countProjectAction、待你决定页同一份，#1221）。
 * 首页只列标题，处理按钮留在待你决定页；点开落到待你决定页对应的那一条。
 */
export function getHomeActionItems(
  board: HomeBoardInput | null | undefined,
  handledKeys: Set<string>,
): HomeActionItem[] {
  const projects = extractProjects(board);
  if (projects.length === 0) return [];
  const items: HomeActionItem[] = [];

  for (const p of projects) {
    if (!p) continue;
    const pane = p.lead?.pane || '';
    const projName = getProjectName(p);

    for (const entry of projectActionEntries(p)) {
      // 首页的 key 带上项目编号：你交代的事里行编号（R2 这类）在各项目之间会重名，
      // 待你决定页靠「记下已见过的行编号」去重，这里不去重，条数必须和 countProjectAction 一样
      const key = `${p.id}:${entryKeyTail(entry)}`;
      if (handledKeys.has(key)) continue;

      const title = homePlain(actionTitle(entry));
      const shownNow = homePlain(actionNow(entry));
      const next = entry.source === 'row' && typeof entry.row.next === 'string' ? homePlain(entry.row.next) : '';

      items.push({
        key,
        projectId: p.id,
        projectName: projName,
        pane,
        saidAt: entry.at,
        title,
        shownNow,
        next,
        inboxKey: entry.inboxKey,
        source: entry.source,
        row: entry.source === 'row' ? entry.row : null,
        project: p,
      });
    }
  }

  return items.sort((a, b) => {
    const tA = a.saidAt ? Date.parse(a.saidAt) || 0 : 0;
    const tB = b.saidAt ? Date.parse(b.saidAt) || 0 : 0;
    return tA - tB;
  });
}

/** 首页 key 的后半段：你交代的事用行编号（与改造前一致），另两种来源用各自的编号 */
function entryKeyTail(entry: ProjectActionEntry): string {
  if (entry.source === 'row') return entry.row.id;
  if (entry.source === 'operate') return 'operate';
  return `held:${entry.held.id}`;
}

/** 待你操作项的标题：三种来源各取自己那一句 */
function actionTitle(entry: ProjectActionEntry): string {
  if (entry.source === 'row') {
    const r = entry.row;
    return typeof r.shown_title === 'string' ? r.shown_title : typeof r.said === 'string' ? r.said : '';
  }
  if (entry.source === 'operate') return entry.operate.text;
  // 条目没有原文时退回契约规定的原因文字（docs/design/rules.md 的发件箱表），按状态分别取
  if (entry.held.text) return entry.held.text;
  return entry.held.status === 'uncertain' ? '这句话可能没送到' : '这句话没送到'; // copy-ok: 契约规定的原因文字
}

/** 待你操作项的现状一句：行取 shown_now，其余列出那条话的原因 */
function actionNow(entry: ProjectActionEntry): string {
  if (entry.source === 'row') {
    return typeof entry.row.shown_now === 'string' ? entry.row.shown_now : '';
  }
  if (entry.source === 'operate') return entry.operate.said;
  return entry.held.status === 'uncertain' ? '不确定 · 这句话可能没送到' : '未送达 · 这句话没送到'; // copy-ok: 契约（docs/design/rules.md 发件箱表）规定的原因文字
}

/**
 * 提取已回答待确认的提问卡片
 */
export function getHomeAnsweredItems(board: HomeBoardInput | null | undefined): HomeQuestionItem[] {
  const projects = extractProjects(board);
  if (projects.length === 0) return [];
  const items: HomeQuestionItem[] = [];

  for (const p of projects) {
    if (!p || !p.lead || !isRecord(p.lead)) continue;
    const pane = p.lead.pane || '';
    const projName = getProjectName(p);
    const report = isRecord(p.lead.report) ? p.lead.report : undefined;
    const askList = Array.isArray(report?.asks) ? report?.asks : [];

    for (const askItem of askList) {
      if (!isRecord(askItem)) continue;
      const isConfirming =
        askItem.awaiting_confirm === true || (Boolean(askItem.answered) && !askItem.dismissed);
      if (!isConfirming) continue;

      const qText = typeof askItem.question === 'string' ? askItem.question : '';
      const askId = String(askItem.ask_id || askItem.card_key || qText);
      items.push({
        key: `ask:${pane}:${askId}`,
        projectId: p.id,
        projectName: projName,
        pane,
        fromAt: typeof askItem.from_at === 'string' ? askItem.from_at : null,
        title: homePlain(qText),
        ask: askItem,
      });
    }
  }

  return items;
}

/**
 * 首页取 /api/board 时带的 since（epoch 秒，#1499）。
 * 上次查看的时刻早于默认完成记录的起点（board.done_since，最近一天）时才带；否则返回 undefined，沿用默认。
 * defaultDoneSinceMs 是还没带 since 时看板返回的 done_since（毫秒）；还没取到时为 null。
 */
export function homeBoardSinceSec(sinceMs: number, defaultDoneSinceMs: number | null): number | undefined {
  if (defaultDoneSinceMs === null || !Number.isFinite(sinceMs)) return undefined;
  if (sinceMs >= defaultDoneSinceMs) return undefined;
  return Math.floor(sinceMs / 1000);
}

/**
 * 标题和列表实际覆盖的起点（毫秒）：不早于看板返回的 done_since。
 * 后台最多回溯 7 天，超过的时刻在 done_since 里已钳到 7 天，这里跟着钳，标题写的就是实际起点。
 */
export function effectiveSinceMs(sinceMs: number, doneSinceMs: number | null): number {
  if (doneSinceMs === null || !Number.isFinite(doneSinceMs)) return sinceMs;
  return Math.max(sinceMs, doneSinceMs);
}

/**
 * 新动态完成的事项
 */
export function getHomeDoneItems(
  board: HomeBoardInput | null | undefined,
  sinceMs: number,
): HomeDoneItem[] {
  const projects = extractProjects(board);
  if (projects.length === 0) return [];
  const out: HomeDoneItem[] = [];
  const notDoneReasons = new Set(['NOT_PLANNED', 'DUPLICATE']);

  for (const p of projects) {
    if (!p || !isRecord(p)) continue;
    const log = Array.isArray(p.done_log) ? p.done_log : [];
    const projName = getProjectName(p);

    const fresh: Record<string, unknown>[] = [];
    for (const item of log) {
      if (!isRecord(item)) continue;
      const at = Date.parse(String(item.at || ''));
      if (Number.isFinite(at) && at > sinceMs) {
        fresh.push(item);
      }
    }

    const byPr = new Set<number>();
    for (const e of fresh) {
      if (e.kind === 'pr' && Array.isArray(e.closes)) {
        for (const c of e.closes) {
          if (typeof c === 'number') byPr.add(c);
        }
      }
    }

    const findIssueTitle = (num: number) => {
      for (const item of log) {
        if (isRecord(item) && item.kind === 'issue' && item.number === num && typeof item.title === 'string') {
          return item.title;
        }
      }
      const fromRows = (p.rows || []).find((r) => r.type === 'item' && r.number === num);
      return fromRows?.title || '';
    };

    for (const e of fresh) {
      const at = Date.parse(String(e.at || ''));
      if (e.kind === 'pr') {
        const titleStr = typeof e.title === 'string' ? e.title.trim() : '';
        const closes = Array.isArray(e.closes) ? e.closes : [];
        let fallback = '';
        for (const c of closes) {
          if (typeof c === 'number') {
            const found = findIssueTitle(c);
            if (found) {
              fallback = found;
              break;
            }
          }
        }
        const t = titleStr || fallback;
        const text = t ? `${t}（已合并）` : 'PR 已合并';
        out.push({ at, text: homePlain(text), projectName: projName });
      } else if (e.kind === 'issue') {
        const num = typeof e.number === 'number' ? e.number : -1;
        if (byPr.has(num)) continue;
        const reason = typeof e.reason === 'string' ? e.reason.toUpperCase() : '';
        if (notDoneReasons.has(reason)) continue;
        const titleStr = typeof e.title === 'string' ? e.title.trim() : '';
        if (!titleStr) continue;
        out.push({ at, text: homePlain(`${titleStr}（已完成）`), projectName: projName });
      }
    }
  }

  return out.sort((a, b) => b.at - a.at);
}

/**
 * 提取所有异常
 */
export function getHomeAnomalies(board: HomeBoardInput | null | undefined): HomeAnomalyItem[] {
  const projects = extractProjects(board);
  if (projects.length === 0) return [];
  const out: HomeAnomalyItem[] = [];

  for (const p of projects) {
    if (!p || !p.lead || !isRecord(p.lead)) continue;
    // 与「新增异常」数同一份判定（model/counts 的 unhandledAnomaliesOf）
    const anoms = unhandledAnomaliesOf(p);
    const projName = getProjectName(p);
    const pane = p.lead.pane || '';
    const isBlocked = p.lead.status === 'blocked';

    for (const e of anoms) {
      let iso: string | null = null;
      const health = isRecord(p.lead.health) ? p.lead.health : undefined;
      const probSince = isRecord(health?.problems_since) ? health.problems_since : undefined;

      if (e.kind === 'problem' && probSince) {
        const val = probSince[e.text];
        if (typeof val === 'string') {
          iso = val;
        }
      } else if (typeof p.lead.anomaly_since === 'string') {
        iso = p.lead.anomaly_since;
      }

      const at = iso ? Date.parse(iso) : null;
      const validAt = Number.isFinite(at) ? at : null;
      const text = e.kind === 'row' && e.title
        ? homeBare(`${e.title}：${String(e.text).replace(/^#\d+\s*/, '')}`)
        : homeBare(e.text);

      out.push({
        key: `anom:${p.id}:${e.kind}:${e.text}`,
        text,
        projectName: projName,
        projectId: p.id,
        pane,
        at: validAt,
        canAskLead: true,
        isBlocked,
      });
    }
  }

  return out;
}

/**
 * 提取领队最新回复（左栏待查看，但不是在等 Owner 答题的回复）
 */
export function getHomeLeadReplies(board: HomeBoardInput | null | undefined): HomeLeadReplyItem[] {
  const projects = extractProjects(board);
  if (projects.length === 0) return [];
  const out: HomeLeadReplyItem[] = [];

  for (const p of projects) {
    if (!p || !p.lead || !isRecord(p.lead)) continue;
    if (isGlanceProject(p)) {
      const lastEx = isRecord(p.lead.last_exchange) ? p.lead.last_exchange : undefined;
      const leadMsg = isRecord(lastEx?.lead) ? lastEx?.lead : undefined;
      const at = leadMsg?.at ? Date.parse(String(leadMsg.at)) : null;
      const rawText = typeof leadMsg?.text === 'string' ? leadMsg.text : '';
      const text = homePlain(rawText).replace(/[`*_~>#|]+/g, '').replace(/\s+/g, ' ').trim();

      out.push({
        key: `reply:${p.id}`,
        projectName: getProjectName(p),
        projectId: p.id,
        at: Number.isFinite(at) ? at : null,
        text,
      });
    }
  }

  return out;
}
