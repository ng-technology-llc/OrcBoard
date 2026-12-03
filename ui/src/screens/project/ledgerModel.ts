/**
 * 项目页「工单进度」的数据整理：把看板给的 glance 分成五组（最近完成、待你决定、待你操作、进行中、未开始），
 * 并给出每组标题指向工单页的地址。只做整理，不数数（数字取 glance 里后台给的那四个数）。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { Project } from '../../api/types';
import { issueStep } from '../../model/progress';
import { isRecord, numField, strField } from './fields';

type Glance = NonNullable<Project['glance']>;
export type GlanceItem = Glance['groups']['you']['items'][number];

export type LedgerKey = 'closed' | 'you' | 'waiting' | 'doing' | 'nobody';

export interface LedgerWindow {
  key: string;
  name: string;
  /** 窗格名（打开详情侧栏用）：后台给了 pane 就用它，没有就取 key 去掉 `ag:` 前缀；都没有为 null */
  pane: string | null;
  role: string | null;
  model: string | null;
  status: string;
  /** 本窗口在等的后台任务个数 */
  waiting: number;
}

export interface LedgerEntry {
  key: string;
  number: number | null;
  title: string;
  plain: string | null;
  /** 状态词：进行中的单写「阶段 责任方」，其余原样取后台给的阶段 */
  stage: string;
  /** 红色提示：要你决定什么 */
  ask: string | null;
  action: string | null;
  askId: string | null;
  relay: string | null;
  windows: LedgerWindow[];
  /** 同一张单有几条等你操作的说明 */
  waitingTexts: string[];
  closedAgo: number | null;
  url: string | null;
}

export interface LedgerGroup {
  key: LedgerKey;
  title: string;
  mark: string;
  entries: LedgerEntry[];
  /** 展示条数之外还有多少 */
  more: number;
  /** 工单页里对应的筛选地址 */
  href: string;
}

export interface LedgerLooseWorker {
  key: string;
  name: string;
  title: string;
  model: string | null;
  waiting: number;
}

export const LEDGER_TITLES: Record<LedgerKey, string> = {
  closed: '最近完成',
  you: '待你决定',
  waiting: '待办',
  doing: '进行中',
  nobody: '未开始',
};

const LEDGER_MARKS: Record<LedgerKey, string> = {
  closed: '✓',
  you: '●',
  waiting: '●',
  doing: '✻',
  nobody: '□',
};

/** 工单页里这几组的筛选名 */
const FILTER_NAMES: Record<LedgerKey, string> = {
  closed: 'closed',
  you: 'decide',
  waiting: 'wait',
  doing: 'doing',
  nobody: 'nobody',
};

const ORDER: readonly LedgerKey[] = ['closed', 'you', 'waiting', 'doing', 'nobody'];

/** 用在本组的阶段词：后台没给阶段时的兜底 */
const DEFAULT_STAGE: Record<LedgerKey, string> = {
  closed: '已完成',
  you: '待你决定',
  waiting: '待办',
  doing: '进行中',
  nobody: '未开始',
};

/**
 * 台账各组和数字链到工单页的地址。「最近完成」是工单页现成的「近 7 天关闭」筛选带上本项目
 * （`#issues?p=<ws>&closed=1`，和工单页 hashFromFilters 的写法一致；成果页已拿掉，#2011）；
 * 其余几组照旧地址 `#issues/<ws>/<进度>`。
 */
export function issuesHref(ws: string, key: LedgerKey): string {
  if (key === 'closed') return `#issues?p=${encodeURIComponent(ws)}&closed=1`;
  return `#issues/${encodeURIComponent(ws)}/${FILTER_NAMES[key]}`;
}

/** 项目页「问领队」预填到领队输入框的草稿（不发送），与工单页的口径一致 */
export function askLeadText(entry: LedgerEntry): string {
  return `关于 #${entry.number ?? ''}「${entry.title}」：现在要我决定什么？请用选择题问我。`;
}

type Agent = NonNullable<Project['all_agents']>[number];
type Ask = NonNullable<NonNullable<Project['lead']>['report']>['asks'][number]; // copy-ok: 契约字段名

/** 答题卡的钥匙：后台给的 ask_id，没有就用序号（答题卡面板和工单行用同一套） */
export function askKey(ask: Ask, index: number): string {
  return strField(ask, 'ask_id') ?? strField(ask, 'id') ?? `ask-${index}`;
}

/** 这张工单对应领队还没答的哪道题：题面里写着 #编号（后台 domain/glance.py 的 _decide_ask 也是这样找的） */
function askKeyFor(number: number | null, asks: readonly Ask[]): string | null {
  if (number === null) return null;
  const pattern = new RegExp(`#${number}(?!\\d)`);
  const index = asks.findIndex((a) => a.answered !== true && pattern.test(a.question));
  const found = asks[index];
  return found ? askKey(found, index) : null;
}

/** 窗口行：名字、角色、模型、状态都取后台给的（契约字段）；窗格、「在等后台任务」和异常按名字到项目的工人里取 */
function windowsOf(item: GlanceItem, agents: readonly Agent[]): LedgerWindow[] {
  const raw: unknown = item.windows;
  if (!Array.isArray(raw)) return [];
  const out: LedgerWindow[] = [];
  raw.forEach((w: unknown, index) => {
    if (!isRecord(w)) return;
    const name = strField(w, 'name');
    if (!name) return;
    const agent = agents.find((a) => a.name === name);
    // 后台的窗口行只给 name、role、model、status；额度用完这类异常在 worker 行上（domain/issues.py），
    // 按名字到项目的工人里取，到不到了就不写异常
    const quota = agent?.anomaly_kind === 'quota' && agent.anomaly ? `▲ ${agent.anomaly}` : null;
    out.push({
      key: `${name}-${index}`,
      name,
      pane: agent?.pane ?? null,
      role: strField(w, 'role'),
      model: strField(w, 'model'),
      status: quota ?? strField(w, 'status') ?? '正在进行',
      waiting: agent?.waiting_background ?? 0,
    });
  });
  return out;
}

function waitingTextsOf(item: GlanceItem): string[] {
  const texts = item.waiting_owner_texts;
  if (Array.isArray(texts) && texts.length > 0) return texts.filter((t) => t.length > 0);
  const single = item.waiting_on;
  return typeof single === 'string' && single.length > 0 ? [single] : [];
}

/**
 * 进行中的工单写「阶段 责任方」（实现中 pa-x701、等待 CI CI）：阶段与责任方按看板里的工人、PR、检查算（model/progress.ts 的 issueStep）。
 * 算不出来（没有工人也没有开着的 PR）时仍写后台给的阶段。
 */
function stageOf(item: GlanceItem, key: LedgerKey, number: number | null, project: Project): string {
  // 后台给的阶段词还是旧名「待你操作」（后台未改名）：界面上写新名「待办」（#1378）
  const given = item.stage === '待你操作' ? '待办' : (item.stage ?? DEFAULT_STAGE[key]);
  if (key !== 'doing' || number === null) return given;
  const step = issueStep(project, number);
  const known = step.doers.length > 0 || step.pr !== null;
  if (!known || !step.holder) return given;
  return `${step.stage} ${step.holder}`;
}

function entryOf(item: GlanceItem, key: LedgerKey, index: number, project: Project): LedgerEntry {
  const number = typeof item.number === 'number' ? item.number : numField(item, 'number');
  const ask = item.ask;
  const askId = askKeyFor(number, project.lead?.report?.asks ?? []);
  return {
    key: `${key}-${number ?? 'x'}-${index}`,
    number,
    title: item.title ?? item.plain ?? '',
    plain: item.plain ?? null,
    stage: stageOf(item, key, number, project),
    ask: ask && ask.length > 0 ? ask : null,
    // 按钮不是后台给的：待你决定的单，有题的去回答，找不到题的问领队；看板猜的等待不给按钮
    action: key === 'you' ? (askId ? '去回答' : '问领队') : null, // copy-ok: 按钮文字，与 Ledger.tsx 的匹配值一致
    askId,
    relay: item.relay ?? null,
    windows: windowsOf(item, project.all_agents ?? []),
    waitingTexts: waitingTextsOf(item),
    closedAgo: typeof item.closed_ago === 'number' ? item.closed_ago : null,
    url: item.url ?? null,
  };
}

/** 「待你操作」不是「待你决定」：后台把它放在待你决定里时，在这里拆出来 */
function isWaitingStage(item: GlanceItem): boolean {
  return item.stage === '待你操作';
}

function groupItems(glance: Glance, key: 'closed' | 'you' | 'doing' | 'nobody' | 'waiting'): GlanceItem[] {
  const group = glance.groups[key];
  if (!group || !Array.isArray(group.items)) return [];
  return group.items;
}

function groupMore(glance: Glance, key: LedgerKey): number {
  const group = glance.groups[key];
  return group && typeof group.more === 'number' ? group.more : 0;
}

export function buildLedger(project: Project): LedgerGroup[] {
  const glance = project.glance;
  if (!glance) return [];
  const youAll = groupItems(glance, 'you');
  const lists: Record<LedgerKey, GlanceItem[]> = {
    closed: groupItems(glance, 'closed'),
    you: youAll.filter((item) => !isWaitingStage(item)),
    waiting: [...groupItems(glance, 'waiting'), ...youAll.filter(isWaitingStage)],
    doing: groupItems(glance, 'doing'),
    nobody: groupItems(glance, 'nobody'),
  };
  return ORDER.map((key) => ({
    key,
    title: LEDGER_TITLES[key],
    mark: LEDGER_MARKS[key],
    entries: lists[key].map((item, index) => entryOf(item, key, index, project)),
    more: groupMore(glance, key),
    href: issuesHref(project.id, key),
  }));
}

/** 没有挂到开着的工单上的工人窗口（后台放在 glance.loose） */
export function looseWorkers(project: Project): LedgerLooseWorker[] {
  const loose = project.glance?.loose;
  if (!Array.isArray(loose)) return [];
  return loose.map((w, index) => ({
    key: `${w.name}-${index}`,
    name: w.name,
    title: w.title,
    model: w.model,
    waiting: typeof w.waiting === 'number' ? w.waiting : 0,
  }));
}
