/**
 * CI 队列的任务项：结论与状态词、任务标题、各段里一项的文字与状态。
 * 依据：docs/design/ci-queue.md「任务的一项」「运行中」「排队中」「最近完成」「页尾」。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { JobItem, PoolItem } from '../../api/gen/endpoints/ci';
import { durationText, mdHmOf, hmsOf, minutesAgoText, runningText, shortRepo, waitedText } from './format';
import type { CiStatus, CiWorkerView, JobView, SubPart } from './types';

/** 排队超过这个秒数的已完成任务，才在行里写「· 等待 N 分钟」 */
const RECENT_WAIT_NOTE_SEC = 300;

/* ---------- 结论与状态词 ---------- */

export const FAILED_CONCLUSIONS = ['failure', 'timed_out', 'startup_failure'];

const ENDED_WORDS: Record<string, string> = {
  cancelled: '已取消',
  skipped: '已跳过',
  neutral: '无结论',
  action_required: '需要处理',
  stale: '已过期',
};

/** 托管运行器：后端把它归到 hosted 池，或者标签是 GitHub 托管的系统标签 */
export function isHosted(job: JobItem): boolean {
  if (job.pool === 'hosted') return true;
  return (job.labels ?? []).some((l) => /^(ubuntu|macos|windows)-/.test(l));
}

/** 结论 → 状态词：✓ 已通过（绿）、▲ 未通过（琥珀）、其余为灰色 – */
export function conclusionStatus(job: JobItem): CiStatus {
  const c = job.conclusion ?? '';
  if (c === 'success') return { tone: 'green', mark: '✓', word: '已通过' };
  if (FAILED_CONCLUSIONS.includes(c)) return { tone: 'amber', mark: '▲', word: '未通过' };
  const word = ENDED_WORDS[c] ?? '结论不明';
  return { tone: 'end', mark: '–', word };
}

/** 任务标题：工单号和标题 · 任务名；合入 main 与议题事件有各自的写法 */
export function jobTitle(job: JobItem): string {
  const link = job.link;
  const name = job.job ?? job.workflow ?? '';
  let head: string;
  if (link?.kind === 'issue' && link.issue !== null) {
    head = `#${link.issue} ${link.title ?? ''}`.trim();
  } else if (job.branch === 'main') {
    head = 'main 合入后的检查';
  } else if (job.event === 'issues' || link?.kind === 'issue_event') {
    head = `议题事件：${link?.title ?? job.title ?? ''}`;
  } else {
    head = job.branch ?? job.title ?? '';
  }
  if (!head) return name || shortRepo(job.repo);
  return name ? `${head} · ${name}` : head;
}

function jobKey(job: JobItem, prefix: string, index: number): string {
  return `${prefix}-${job.repo}-${job.run_id}-${job.job_id ?? 'x'}-${index}`;
}

/** 接口的 link.workers 是 {name, status, label} 对象（ci_queue.py 的 _workers_of）；页面只取名字和状态文字 */
function workersOf(job: JobItem): { workers: CiWorkerView[]; workersMore: number } {
  const ws = job.link?.workers ?? [];
  const shown = ws.slice(0, 2).map((w) => ({ name: w.name, label: w.label }));
  return { workers: shown, workersMore: Math.max(0, ws.length - 2) };
}

function jobView(job: JobItem, key: string, sub: SubPart[], status?: CiStatus): JobView {
  const w = workersOf(job);
  return {
    key,
    href: job.html_url,
    title: jobTitle(job),
    sub,
    status,
    workers: w.workers,
    workersMore: w.workersMore,
    details: [],
  };
}

/* ---------- 各段的项 ---------- */

export function runningView(job: JobItem, pool: PoolItem, index: number): JobView {
  const sub: SubPart[] = [
    { text: shortRepo(job.repo) },
    { text: job.runner_name ?? pool.label, mono: true },
    { text: runningText(job.running_seconds ?? 0) },
  ];
  return jobView(job, jobKey(job, 'run', index), sub);
}

export function queuedView(job: JobItem, pool: PoolItem, index: number): JobView {
  const sub: SubPart[] = [
    { text: shortRepo(job.repo) },
    { text: pool.label },
    { text: waitedText(job.waiting_seconds ?? 0) },
  ];
  return jobView(job, jobKey(job, 'que', index), sub);
}

function needRunnerPart(job: JobItem, pool: PoolItem): SubPart {
  if (pool.key !== 'other') {
    return { text: `需要 ${pool.label} 的运行器` };
  }
  const wanted = (job.labels ?? []).filter((l) => l.toLowerCase() !== 'self-hosted' && l.trim() !== '');
  if (wanted.length === 0) {
    return { text: '需要专用的运行器' };
  }
  const joined = wanted.join('、');
  return {
    text: `需要 ${joined} 的运行器`,
    runs: [{ text: '需要 ' }, { text: joined, mono: true }, { text: ' 的运行器' }],
  };
}

export function noRunnerView(job: JobItem, pool: PoolItem, index: number): JobView {
  const sub: SubPart[] = [
    { text: shortRepo(job.repo) },
    needRunnerPart(job, pool),
    { text: waitedText(job.waiting_seconds ?? 0) },
  ];
  return jobView(job, jobKey(job, 'norun', index), sub);
}

export function plainWaitView(job: JobItem, pool: PoolItem, index: number, prefix: string): JobView {
  const sub: SubPart[] = [
    { text: shortRepo(job.repo) },
    { text: pool.label },
    { text: waitedText(job.waiting_seconds ?? 0) },
  ];
  return jobView(job, jobKey(job, prefix, index), sub);
}

function runTimeText(sec: number): string {
  return sec < 60 ? '运行不到 1 分钟' : `运行 ${durationText(sec)}`;
}

export function recentView(job: JobItem, index: number, nowSec: number): JobView {
  const status = conclusionStatus(job);
  const sub: SubPart[] = [
    { text: shortRepo(job.repo) },
    { text: runTimeText(job.running_seconds ?? 0) },
  ];
  const completedMs = job.completed_at ? new Date(job.completed_at).getTime() : NaN;
  if (!Number.isNaN(completedMs)) {
    sub.push({ text: minutesAgoText(nowSec - completedMs / 1000) });
  }
  if ((job.waiting_seconds ?? 0) > RECENT_WAIT_NOTE_SEC) {
    sub.push({ text: `等待 ${durationText(job.waiting_seconds ?? 0)}` });
  }
  const view = jobView(job, jobKey(job, 'rec', index), sub, status);
  if (isHosted(job)) {
    view.title = `${view.title}（GitHub 托管）`;
  }
  return view;
}

export function joblessView(job: JobItem, index: number, prefix: string): JobView {
  const sub: SubPart[] = [{ text: shortRepo(job.repo) }, { text: waitedText(job.waiting_seconds ?? 0) }];
  return jobView(job, jobKey(job, prefix, index), sub);
}

/** 创建时刻：有 created_at 用它；没有就由已等待秒数推算（页面上的时刻与 GitHub 对得上） */
export function createdSecOf(job: JobItem, nowSec: number): number | null {
  if (job.created_at) {
    const ms = new Date(job.created_at).getTime();
    if (!Number.isNaN(ms)) return ms / 1000;
  }
  if (job.waiting_seconds !== null && job.waiting_seconds !== undefined) return nowSec - job.waiting_seconds;
  return null;
}

export function startingView(job: JobItem, index: number, nowSec: number): JobView {
  const created = createdSecOf(job, nowSec);
  const sub: SubPart[] = [
    { text: shortRepo(job.repo) },
    { text: created !== null ? `创建于 ${hmsOf(created, nowSec)}` : '创建时刻未知' },
    { text: '任务生成中' },
  ];
  return jobView(job, jobKey(job, 'start', index), sub);
}

export function stuckView(job: JobItem, index: number, nowSec: number): JobView {
  const created = createdSecOf(job, nowSec);
  const details = [
    `${job.workflow ?? shortRepo(job.repo)} · 创建于 ${created !== null ? mdHmOf(created, nowSec) : '未知'} · 未生成任务`,
  ];
  if (job.link?.state === 'closed') details[0] = `${details[0]} · 工单已关闭`;
  return {
    key: jobKey(job, 'stuck', index),
    href: job.html_url,
    title: job.workflow ?? shortRepo(job.repo),
    sub: [],
    workers: [],
    workersMore: 0,
    details,
  };
}
