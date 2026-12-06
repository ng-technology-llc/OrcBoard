// 接力在跑的单不再写成等待领队处理（#41）：issueStep、doingLine、whereabouts 认 glance.relay_steps。
//
// 后台在速览里发 relay_steps：{ "<单号>": "<step>" }，收的是接力还在跑的单。单子开着、没有窗口在工作、
// relay_steps 里有这张单、步骤又不是 woken 时：
// - issueStep 的阶段是「接力运行中」，经手是「接力」，pr 取开着的 PR 号（没有就是 null）；
// - 页头那一行（doingLine）括号里写「N 项接力运行中」，格式不变；
// - 没在工作的工人（whereabouts）归到「接力运行中」，why 写「接力 · <步骤>」，步骤就是 relay_steps 里的值。
// woken 是接力停下来叫醒领队，照旧写等待领队处理；没有接力时和以前一样。
//
// 标了「不变式」的用例今天就通过，实现以后必须照旧通过；其余用例今天不通过，等实现。
// 数据都是这里现造的：一个项目两张单，#41 是被核的单，#38 已关闭并合并。
import { describe, expect, it } from 'vitest';
import { PLACES, anomalies, doingLine, issueStep, leadsOf, questionsOf, whereabouts, workerPlaces, type Agent, type LeadMonitor, type Pr, type Project, type RowItem } from './progress';

const LEAD: Agent = { name: 'lead-board', pane: 'w1:1', status: 'idle' };
const OPEN_PR: Pr = { state: 'OPEN', number: 57, ci: 'pass' };
const RED_PR: Pr = { state: 'OPEN', number: 57, ci: 'fail' };
const PENDING_PR: Pr = { state: 'OPEN', number: 57, ci: 'pending' };

/** 一个挂在工单上的工人窗口；默认交了活、没在工作 */
function worker(name: string, word: string, issue: number, over: Partial<Agent> = {}): Agent {
  return { name, pane: `w1:${name}`, worker: true, worker_issue: issue, role: { word, kind: 'worker' }, status: 'done', for_seconds: 600, ...over };
}
const working = (name: string, word: string, issue: number): Agent => worker(name, word, issue, { status: 'working', for_seconds: 120 });
const row = (number: number, title: string, prs: Pr[] = [], issue_state = 'OPEN'): RowItem => ({ type: 'item', number, title, issue_state, prs });
/** 速览里的 relay_steps：接力还在跑的单各是哪一步 */
const relay = (steps: Record<string, string>): Project['glance'] => ({ relay_steps: steps });

const TESTER = worker('tw-x41', '测试', 41);
const CLOSED_ROW = row(38, '工单页补排序', [{ state: 'MERGED', number: 52, ci: 'pass' }], 'CLOSED');

interface Bench { prs?: Pr[]; glance?: Project['glance']; agents?: Agent[]; }
/** #41 开着（PR 由 prs 给，默认没有），写测试的窗口交了活；#38 已关闭并合并 */
function bench({ prs = [], glance, agents = [TESTER] }: Bench = {}): Project {
  return {
    id: 'w1',
    lead: LEAD,
    all_agents: [LEAD, ...agents, worker('im-x38', '实现', 38)],
    rows: [row(41, '聊天页页头的状态行', prs), CLOSED_ROW],
    glance,
  };
}

interface RunningCase { name: string; prs: Pr[]; step: string; pr: number | null; }
/** 接力在跑、步骤不是 woken：按 PR 的四种情况各一例 */
const RUNNING: RunningCase[] = [
  { name: '没有 PR', prs: [], step: 'waiting_implementer', pr: null },
  { name: 'PR 待评审', prs: [OPEN_PR], step: 'waiting_review', pr: 57 },
  { name: 'PR 的 CI 未通过', prs: [RED_PR], step: 'waiting_fixer', pr: 57 },
  { name: 'PR 检查中', prs: [PENDING_PR], step: 'reviewed', pr: 57 },
];

interface QuietCase { name: string; glance: Project['glance']; }
/** 没有接力在跑，或者接力停下来叫醒了领队（woken） */
const QUIET: QuietCase[] = [
  { name: '回包里没有 glance', glance: undefined },
  { name: 'glance 是 null', glance: null },
  { name: 'relay_steps 是 null', glance: { relay_steps: null } },
  { name: 'relay_steps 是空的', glance: relay({}) },
  { name: 'relay_steps 里只有别的工单', glance: relay({ '40': 'waiting_review' }) },
  { name: '步骤是 woken', glance: relay({ '41': 'woken' }) },
];

describe('issueStep：接力运行中的工单', () => {
  it.each(RUNNING)('$name、接力运行中：阶段是「接力运行中」，经手是「接力」', ({ prs, step, pr }) => {
    const p = bench({ prs, glance: relay({ '41': step }) });
    expect(issueStep(p, 41)).toMatchObject({ n: 41, stage: '接力运行中', holder: '接力', pr, live: false, unknown: false, doers: [] });
  });

  it('按工单号分别判断：列出的工单是「接力运行中」，woken 的和未列出的不变', () => {
    const p: Project = {
      id: 'w1',
      lead: LEAD,
      all_agents: [LEAD, TESTER, worker('im-x43', '实现', 43), worker('im-x45', '实现', 45)],
      rows: [row(41, '聊天页页头的状态行'), row(43, '侧栏工人分组'), row(45, '速览补一个字段')],
      glance: relay({ '41': 'waiting_review', '43': 'woken' }),
    };
    expect(issueStep(p, 41)).toMatchObject({ stage: '接力运行中', holder: '接力' });
    expect(issueStep(p, 43)).toMatchObject({ stage: '等待领队处理', holder: '领队' });
    expect(issueStep(p, 45)).toMatchObject({ stage: '等待领队处理', holder: '领队' });
  });

  it.each(QUIET)('不变式 · $name：照旧只看 PR', ({ glance }) => {
    expect(issueStep(bench({ glance }), 41)).toMatchObject({ stage: '等待领队处理', holder: '领队', pr: null });
    expect(issueStep(bench({ glance, prs: [OPEN_PR] }), 41)).toMatchObject({ stage: '等待评审', holder: '领队', pr: 57 });
    expect(issueStep(bench({ glance, prs: [RED_PR] }), 41)).toMatchObject({ stage: 'CI 未通过', holder: '领队', pr: 57 });
    expect(issueStep(bench({ glance, prs: [PENDING_PR] }), 41)).toMatchObject({ stage: '等待 CI', holder: 'CI', pr: 57 });
  });

  it('不变式 · 有窗口工作中：写这个窗口的阶段，接力运行中也一样', () => {
    const p = bench({ agents: [TESTER, working('im-x41', '实现', 41)], glance: relay({ '41': 'waiting_implementer' }) });
    expect(issueStep(p, 41)).toMatchObject({ stage: '实现中', holder: 'im-x41', live: true });
  });

  it('不变式 · 已关闭、状态未知的工单先判断：relay_steps 里列着也不写「接力运行中」', () => {
    const p = bench({ agents: [TESTER, worker('im-x77', '实现', 77)], glance: relay({ '38': 'post_merge_check', '77': 'waiting_review' }) });
    expect(issueStep(p, 38)).toMatchObject({ stage: '已合并', holder: null, pr: 52 });
    expect(issueStep(p, 77)).toMatchObject({ stage: '状态未知', holder: null, unknown: true });
  });
});

describe('doingLine：页头名字下面那一行', () => {
  it.each(RUNNING)('$name、接力运行中：括号里写「1 项接力运行中」', ({ prs, step }) => {
    const line = doingLine(bench({ prs, glance: relay({ '41': step }) }));
    expect(line).toBe('领队空闲 · 1 项进行中（1 项接力运行中）');
    for (const wrong of ['等待领队处理', '等待评审', 'CI 未通过']) expect(line).not.toContain(wrong);
  });

  it('多项工单合计，格式不变：「N 项进行中（…）」', () => {
    const p: Project = {
      id: 'w1',
      lead: { ...LEAD, status: 'working' },
      all_agents: [LEAD, TESTER, working('im-x42', '实现', 42), worker('im-x44', '实现', 44)],
      rows: [row(41, '聊天页页头的状态行'), row(42, '工单页补排序'), row(44, '侧栏工人分组', [OPEN_PR])],
      glance: relay({ '41': 'waiting_implementer', '44': 'waiting_review' }),
    };
    expect(doingLine(p)).toBe('领队工作中 · 3 项进行中（2 项接力运行中，1 项实现中）');
  });

  it.each(QUIET)('不变式 · $name：照旧写「1 项等待领队处理」', ({ glance }) => {
    expect(doingLine(bench({ glance }))).toBe('领队空闲 · 1 项进行中（1 项等待领队处理）');
  });
});

describe('whereabouts：未工作的工人归到哪一组', () => {
  it.each(RUNNING)('$name、接力运行中：归到「接力运行中」，why 是「接力 · 步骤」', ({ prs, step }) => {
    const p = bench({ prs, glance: relay({ '41': step }) });
    expect(whereabouts(p, TESTER)).toEqual({ bucket: '接力运行中', why: `接力 · ${step}` });
  });

  it('空闲（idle）的工人也一样', () => {
    const idle = worker('im-x41', '实现', 41, { status: 'idle', brief: '等待下一步' });
    const p = bench({ agents: [idle], glance: relay({ '41': 'waiting_review' }) });
    expect(whereabouts(p, idle)).toEqual({ bucket: '接力运行中', why: '接力 · waiting_review' });
  });

  it.each(QUIET)('不变式 · $name：照旧归到「等待领队处理」', ({ glance }) => {
    expect(whereabouts(bench({ glance }), TESTER)).toEqual({ bucket: '等待领队处理', why: '#41 未关闭，无人接手' });
    expect(whereabouts(bench({ glance, prs: [RED_PR] }), TESTER)).toEqual({ bucket: '等待领队处理', why: 'PR #57 CI 未通过' });
    expect(whereabouts(bench({ glance, prs: [OPEN_PR] }), TESTER)).toEqual({ bucket: '等待领队处理', why: 'PR #57 待合并' });
    expect(whereabouts(bench({ glance, prs: [PENDING_PR] }), TESTER)).toEqual({ bucket: '等待 CI', why: 'PR #57 检查中' });
  });

  it('不变式 · 前面几条判断不变：接力运行中时，异常、额度受阻、等待按键、另有工人工作中、已关闭的不变', () => {
    const glance = relay({ '41': 'waiting_review', '38': 'post_merge_check' });
    const busy = working('tw-x41', '测试', 41);
    expect(whereabouts(bench({ agents: [busy], glance }), busy).bucket).toBe('工作中');
    const odd = worker('tw-x41', '测试', 41, { anomaly: '长时间没有动静' });
    expect(whereabouts(bench({ agents: [odd], glance }), odd)).toEqual({ bucket: '等待领队处理', why: '长时间没有动静' });
    const capped = worker('tw-x41', '测试', 41, { quota: { kind: 'limit' } });
    expect(whereabouts(bench({ agents: [capped], glance }), capped)).toEqual({ bucket: '等待领队处理', why: '额度受阻' });
    const asking = worker('tw-x41', '测试', 41, { status: 'blocked' });
    expect(whereabouts(bench({ agents: [asking], glance }), asking)).toEqual({ bucket: '等待领队处理', why: '等待按键或选择' });
    const reviewer = working('rv-x41', '评审', 41);
    expect(whereabouts(bench({ agents: [TESTER, reviewer], glance }), TESTER)).toEqual({ bucket: '等待评审', why: 'rv-x41 评审中' });
    const closer = worker('im-x38', '实现', 38);
    expect(whereabouts(bench({ glance }), closer)).toEqual({ bucket: '已完成，待关闭', why: '#38 已关闭' });
  });
});

describe('PLACES 和 workerPlaces：工人分组的先后', () => {
  it('「接力运行中」排在「等待 CI」后面，别的组先后不变', () => {
    const places: readonly string[] = PLACES;
    expect(places).toEqual([
      '工作中', '等待评审', '等待修复', '等待测试', '等待实现', '等待合并', '等待 CI', '接力运行中',
      '等待领队处理', '状态未知', '已完成，待关闭', '空闲',
    ]);
  });

  it('工人按组列出：接力运行中的工单上两个已结束的工人在「接力运行中」一组', () => {
    const p: Project = {
      id: 'w1',
      lead: LEAD,
      all_agents: [
        LEAD,
        TESTER,
        worker('im-x41', '实现', 41, { for_seconds: 300 }),
        working('im-x42', '实现', 42),
        worker('im-x43', '实现', 43),
        worker('im-x45', '实现', 45),
      ],
      rows: [row(41, '聊天页页头的状态行', [OPEN_PR]), row(42, '工单页补排序'), row(43, '侧栏工人分组', [PENDING_PR]), row(45, '速览补一个字段')],
      glance: relay({ '41': 'waiting_review' }),
    };
    const groups = workerPlaces(p).groups.map((g) => ({ bucket: g.bucket, names: g.rows.map((r) => r.a.name) }));
    expect(groups).toEqual([
      { bucket: '工作中', names: ['im-x42'] },
      { bucket: '等待 CI', names: ['im-x43'] },
      { bucket: '接力运行中', names: ['im-x41', 'tw-x41'] },
      { bucket: '等待领队处理', names: ['im-x45'] },
    ]);
  });
});

describe('LeadHealth.monitor：监控字段挂载与原有推算兼容', () => {
  const redMonitor: LeadMonitor = {
    level: 'red',
    reasons: [
      {
        key: 'ci_stuck',
        level: 'red',
        message: 'PR #57 长时间卡住',
        detail: { pr: 57, minutes: 45 },
        fingerprint: 'fp-ci-stuck',
      },
    ],
    dispatch_paused: true,
    merge_paused: true,
    inspect_status: 'done',
    checked_at: '2026-11-17T15:58:00Z',
    last_inspect_at: '2026-11-17T15:55:00Z',
    inspect_summary: '连续 3 轮只查看日志，没有推进合入。',
    inspect_reasons: ['建议发送纠偏指令或交接换窗。'],
    draft_nudge: '请优先处理 #41 的 PR #57，不要继续重试无果操作。',
  };

  it('带完整 monitor 时，doingLine、whereabouts、anomalies、questionsOf 与 leadsOf 结果不变', () => {
    const base = bench({ prs: [RED_PR], glance: relay({ '41': 'waiting_fixer' }) });
    const withMonitor: Project = {
      ...base,
      lead: {
        ...LEAD,
        open_asks: 0,
        health: {
          problems: [],
          notice: '监控巡检记录',
          auto_notify: [{ kind: 'ci', state: 'ok', at: 1700000000 }],
          monitor: redMonitor,
        },
      },
    };

    expect(doingLine(withMonitor)).toBe(doingLine(base));
    expect(whereabouts(withMonitor, TESTER)).toEqual(whereabouts(base, TESTER));
    expect(anomalies(withMonitor)).toEqual(anomalies(base));
    expect(questionsOf(withMonitor)).toBe(0);
    expect(leadsOf({ projects: [withMonitor] })).toEqual([withMonitor]);
    expect(withMonitor.lead?.health?.monitor?.level).toBe('red');
    expect(withMonitor.lead?.health?.monitor?.reasons?.[0]?.key).toBe('ci_stuck');
  });

  it('health 或 monitor 为 null / undefined 时安全兼容', () => {
    const nullMonitor: Project = {
      ...bench(),
      lead: { ...LEAD, health: { monitor: null } },
    };
    const emptyHealth: Project = {
      ...bench(),
      lead: { ...LEAD, health: null },
    };

    expect(doingLine(nullMonitor)).toBe(doingLine(emptyHealth));
    expect(leadsOf({ projects: [nullMonitor, emptyHealth] })).toHaveLength(2);
    expect(nullMonitor.lead?.health?.monitor).toBeNull();
    expect(emptyHealth.lead?.health).toBeNull();
  });
});
