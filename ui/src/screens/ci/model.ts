/**
 * CI 队列的视图模型（纯函数）
 * 依据：docs/design/ci-queue.md「页面内容」与「颜色、字号、手机」。
 * 把 /api/ci 的数据整理成页面要的段、项、横幅与页头，组件只负责摆放。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { ApiCi, FailedItem, JobItem, PoolItem } from '../../api/gen/endpoints/ci';
import { hmsOf, hmsOfInput, mdHmOf, scanText, shortRepo, waitedText } from './format';
import {
  FAILED_CONCLUSIONS,
  createdSecOf,
  joblessView,
  noRunnerView,
  plainWaitView,
  queuedView,
  recentView,
  runningView,
  startingView,
  stuckView,
} from './jobs';
import { poolView } from './pools';
import type { BannerLine, CiView, CiViewOptions, JobView } from './types';

export type {
  BannerLine,
  CiStatus,
  CiTone,
  CiView,
  CiViewOptions,
  JobView,
  PoolLine,
  PoolView,
  SubPart,
  SubRun,
} from './types';
export { isHosted, conclusionStatus, jobTitle } from './jobs';
export const POLL_MS = 30_000;
export const FIRST_POLL_MS = 4_000;
export const CATCHUP_MS = 4_000;
export const CATCHUP_TRIES = 4;
/** 单轮读取超过这个秒数，页头说明「本轮读取已进行 N 秒」 */
export const LONG_SCAN_SEC = 45;
/** 最近完成最多显示的条数（已跳过的不占名额） */
export const RECENT_LIMIT = 10;
const LONGEST_PREFIX = '最长';

/** 排队中最久一项的「最长已等待 …」文案；无数据或无排队任务时返回空串，供窄屏在排队段内展示 */
export function longestWaitOf(view: CiView): string {
  if (!view.hasData || view.queued.length === 0) return '';
  return view.summary.split(' · ').find((p) => p.startsWith(LONGEST_PREFIX)) ?? '';
}

/* ---------- 横幅与页头 ---------- */

function lastGoodOf(f: FailedItem): number | null {
  return typeof f.last_good_at === 'number' ? f.last_good_at : null;
}

/** 失败项在横幅里的名字：有仓库取短名，否则取后端给的 name（如「运行器列表」），都没有写「有一项」（#2209） */
function failedNameOf(f: FailedItem): string {
  const repo = shortRepo(f.repo);
  if (repo.trim()) return repo;
  if ('name' in f && typeof f.name === 'string' && f.name.trim()) return f.name;
  return '有一项';
}

/** 「，以下为 HH:MM:SS 的数据」；没有时刻（第一轮就失败）时整句不写，避免「以下为 的数据」（#1194） */
function dataSuffixOf(when: string): string {
  return when ? `，以下为 ${when} 的数据` : '';
}

function bannersOf(ci: ApiCi, nowSec: number, opts: CiViewOptions): BannerLine[] {
  const out: BannerLine[] = [];
  const when = ci.checked_at ? hmsOf(ci.checked_at, nowSec) : '';
  const lastSec = opts.lastDataSec ?? ci.checked_at ?? null;
  const lastWhen = lastSec ? hmsOf(lastSec, nowSec) : when;
  if (opts.disconnectedText) {
    out.push({ key: 'disconnected', text: opts.disconnectedText });
  }
  if (opts.fetchError) {
    out.push({
      key: 'fetch',
      text: `无法读取 CI 队列（${opts.fetchError}）${dataSuffixOf(lastWhen)}`,
    });
  }
  const failed = ci.failed ?? [];
  if (ci.limited_until) {
    out.push({
      key: 'limit',
      text: `GitHub 额度暂时用完，${hmsOfInput(ci.limited_until, nowSec)} 后再读取${dataSuffixOf(when)}`,
    });
  } else if (ci.all_failed && failed.length > 0) {
    const rest = failed.length > 1 ? `；另有 ${failed.length - 1} 项读取失败` : '';
    out.push({ key: 'error', text: `读取出错：${failed[0]?.error ?? ci.error}${rest}${dataSuffixOf(when)}` });
  } else if (failed.length > 0) {
    failed.forEach((f, i) => {
      const name = failedNameOf(f);
      const good = lastGoodOf(f);
      const shown = good !== null ? `显示的是 ${hmsOf(good, nowSec)} 的数据` : '暂无这一项的数据';
      const key = f.repo ? `failed-${f.repo}` : `failed:${i}:${name}`;
      out.push({ key, text: `${name} 读取失败：${f.error}，${shown}，下一轮重试` });
    });
  } else if (ci.error) {
    const text = ci.error.startsWith('无法读取')
      ? `${ci.error}${dataSuffixOf(when)}`
      : ci.stale
        ? `读取出错：${ci.error}${dataSuffixOf(when)}`
        : `无法读取 CI 队列（${ci.error}）${dataSuffixOf(when)}`;
    out.push({ key: 'error', text });
  }
  return out;
}

function ageNoteOf(ageSec: number, interval: number): { bold: boolean; note: string } {
  const late = ageSec > 2 * interval + 30;
  return { bold: late, note: late ? '超过 90 秒未更新' : '' };
}

/* ---------- 总视图 ---------- */

export function buildCiView(ci: ApiCi, nowSec: number, opts: CiViewOptions = {}): CiView {
  const hasData = ci.checked_at !== null && ci.checked_at !== undefined;
  const pools = ci.pools ?? [];
  const jobless = ci.jobless ?? [];
  const interval = ci.interval_seconds ?? 30;
  const ageSec = hasData ? nowSec - (ci.checked_at ?? 0) : 0;
  const age = ageNoteOf(ageSec, interval);
  const scan = opts.scanSec ?? ci.scanning_seconds ?? null;

  const queuedAll: { job: JobItem; pool: PoolItem; index: number }[] = [];
  const runningAll: { job: JobItem; pool: PoolItem; index: number }[] = [];
  const pendingAll: { job: JobItem; pool: PoolItem; index: number }[] = [];
  const waitingAll: { job: JobItem; pool: PoolItem; index: number }[] = [];
  pools.forEach((pool) => {
    (pool.running ?? []).forEach((job, index) => runningAll.push({ job, pool, index }));
    (pool.queued ?? []).forEach((job, index) => queuedAll.push({ job, pool, index }));
    (pool.pending ?? []).forEach((job, index) => pendingAll.push({ job, pool, index }));
    (pool.waiting ?? []).forEach((job, index) => waitingAll.push({ job, pool, index }));
  });

  const runnersKnown = ci.runners_known !== false;
  const noRunnerPoolKeys = new Set(
    runnersKnown
      ? pools
          .filter((p) => {
            const r = p.runners ?? { total: 0, busy: 0, offline: 0 };
            return r.total === 0 || r.offline >= r.total;
          })
          .map((p) => p.key)
      : [],
  );
  const queuedByPool = new Map<string, number>();
  queuedAll.forEach(({ pool }) => queuedByPool.set(pool.key, (queuedByPool.get(pool.key) ?? 0) + 1));

  const running = runningAll
    .slice()
    .sort((a, b) => (b.job.running_seconds ?? 0) - (a.job.running_seconds ?? 0))
    .map(({ job, pool, index }) => runningView(job, pool, index));

  const byWaitDesc = (a: { job: JobItem }, b: { job: JobItem }): number =>
    (b.job.waiting_seconds ?? 0) - (a.job.waiting_seconds ?? 0);
  const queuedSorted = queuedAll.filter(({ pool }) => !noRunnerPoolKeys.has(pool.key)).sort(byWaitDesc);
  const queued = queuedSorted.map(({ job, pool, index }) => queuedView(job, pool, index));
  const longest = queuedSorted[0]?.job.waiting_seconds ?? 0;
  const noRunner = queuedAll
    .filter(({ pool }) => noRunnerPoolKeys.has(pool.key))
    .sort(byWaitDesc)
    .map(({ job, pool, index }) => noRunnerView(job, pool, index));

  const pendingJobs = pendingAll.map(({ job, pool, index }) => plainWaitView(job, pool, index, 'pend'));
  const waiting = waitingAll.map(({ job, pool, index }) => plainWaitView(job, pool, index, 'appr'));
  const pendingRuns = jobless
    .filter((j) => j.jobless_kind === 'pending')
    .map((j, i) => joblessView(j, i, 'prun'));
  const starting = jobless
    .filter((j) => j.jobless_kind === 'starting')
    .map((j, i) => startingView(j, i, nowSec));

  const stuckJobs = jobless.filter((j) => j.jobless_kind === 'stuck');
  const stuckSorted = stuckJobs
    .slice()
    .sort((a, b) => (createdSecOf(a, nowSec) ?? 0) - (createdSecOf(b, nowSec) ?? 0));
  const stuck = stuckSorted.map((j, i) => stuckView(j, i, nowSec));
  const earliest = stuckSorted[0];
  const stuckEarliest = earliest ? mdHmOf(createdSecOf(earliest, nowSec), nowSec) : '';

  const pendingCount = pendingJobs.length + pendingRuns.length;
  const summaryParts: string[] = [];
  let summary = '';
  let extras: string[] = [];
  if (hasData) {
    if (running.length === 0 && queued.length === 0) {
      summary = '没有运行中或排队中的任务';
    } else {
      summaryParts.push(`运行中 ${running.length} 项`);
      summaryParts.push(`排队中 ${queued.length} 项`);
      if (queued.length > 0) summaryParts.push(`${LONGEST_PREFIX}${waitedText(longest)}`);
      summary = summaryParts.join(' · ');
    }
    if (noRunner.length > 0) extras.push(`等运行器上线 ${noRunner.length} 项`);
    if (pendingCount > 0) extras.push(`等待上一次同类运行结束 ${pendingCount} 项`);
    if (waiting.length > 0) extras.push(`等待批准 ${waiting.length} 项`);
    if (starting.length > 0) extras.push(`即将开始的运行 ${starting.length} 个`);
  }

  const recentTop = (ci.recent ?? [])
    .filter((j) => (j.conclusion ?? '') !== 'skipped')
    .slice(0, RECENT_LIMIT);
  const recentFailed: JobView[] = [];
  const recentEnded: JobView[] = [];
  const recentPassed: JobView[] = [];
  recentTop.forEach((job, index) => {
    const view = recentView(job, index, nowSec);
    const c = job.conclusion ?? '';
    if (c === 'success') recentPassed.push(view);
    else if (FAILED_CONCLUSIONS.includes(c)) recentFailed.push(view);
    else recentEnded.push(view);
  });

  const repoNames: string[] = [];
  const repoNotes: string[] = [];
  const repoList = ci.repos ?? [];
  const seen = new Set<string>();
  repoList.forEach((r) => {
    if (seen.has(r.repo)) return;
    seen.add(r.repo);
    repoNames.push(shortRepo(r.repo));
    if (!r.open) {
      repoNotes.push(`${shortRepo(r.repo)} 的工作区已关闭，继续跟踪到 ${mdHmOf(typeof r.until === 'number' || typeof r.until === 'string' ? r.until : null, nowSec)}。`);
    }
  });

  const pools_ = pools
    .filter((p) => !(p.key === 'other' && (p.runners?.total ?? 0) === 0))
    .map((p) => poolView(p, queuedByPool.get(p.key) ?? 0, runnersKnown));

  return {
    hasData,
    clock: hasData ? hmsOf(ci.checked_at ?? 0, nowSec) : '',
    ageSec,
    ageBold: hasData && (age.bold || ci.stale),
    ageNote: hasData ? age.note : '',
    scanNote: scan !== null && scan > LONG_SCAN_SEC ? `本轮读取已进行 ${scanText(scan)}` : '',
    summary,
    extras,
    noDataText: noDataTextOf(ci, opts, scan),
    banners: bannersOf(ci, nowSec, opts),
    running,
    queued,
    noRunner,
    waiting,
    pendingJobs,
    pendingRuns,
    starting,
    pools: pools_,
    recentFailed,
    recentEnded,
    recentPassed,
    stuck,
    stuckEarliest,
    repoNames,
    repoNotes,
  };
}

/** 这一轮是否出错了：看板读不到、后端报错、限额、部分或全部仓库读取失败 */
function hasError(ci: ApiCi, opts: CiViewOptions): boolean {
  if (opts.disconnectedText) return true;
  if (opts.fetchError) return true;
  if (ci.limited_until) return true;
  if (ci.error) return true;
  return (ci.failed ?? []).length > 0;
}

function noDataTextOf(ci: ApiCi, opts: CiViewOptions, scan: number | null): string {
  if (ci.checked_at !== null && ci.checked_at !== undefined) return '';
  if (ci.waiting_repos) return '暂无数据。看板读出各项目的仓库后开始读取 CI 队列。';
  // 出错时横幅已经写清了原因，各块不再写「第一轮读取进行中」与它矛盾（#1194）
  if (!hasError(ci, opts) && (scan !== null || opts.firstPassSec !== undefined)) {
    const sec = opts.firstPassSec ?? scan ?? 0;
    return `暂无数据，第一轮读取进行中（已 ${Math.floor(sec)} 秒）…`;
  }
  return '暂无数据';
}

