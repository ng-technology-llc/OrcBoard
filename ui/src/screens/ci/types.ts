/**
 * CI 队列视图模型的类型（纯类型，无运行时代码）。
 * 不变式：没有类型断言（as const 除外）。
 */

export type CiTone = 'amber' | 'green' | 'doing' | 'wait' | 'end';

export interface CiStatus {
  tone: CiTone;
  mark: string;
  word: string;
}

export interface SubRun {
  text: string;
  mono?: boolean;
}

export interface SubPart {
  text: string;
  mono?: boolean;
  amber?: boolean;
  /** 一段里只有部分文字用等宽字（如「需要 <标签> 的运行器」）；渲染时按 runs 逐段画 */
  runs?: SubRun[];
}

/** 处理该任务的一个工人窗格：名字，后面跟状态文字（有就写） */
export interface CiWorkerView {
  name: string;
  label: string | null;
}

export interface JobView {
  key: string;
  href: string;
  title: string;
  sub: SubPart[];
  status?: CiStatus;
  workers: CiWorkerView[];
  workersMore: number;
  /** 展开才显示的明细（页尾的卡住运行用） */
  details: string[];
}

export interface PoolLine {
  mark: string;
  tone: CiTone;
  text: string;
}

export interface PoolView {
  key: string;
  label: string;
  runnersKnown: boolean;
  total: number;
  online: number;
  busy: number;
  idle: number;
  offline: number;
  allOffline: boolean;
  untracked: number;
  queuedCount: number;
  headline: string;
  lines: PoolLine[];
  notes: string[];
}

export interface BannerLine {
  key: string;
  text: string;
}

export interface CiViewOptions {
  /** 读取 /api/ci 这一次失败的原因（数据保留为上一次的） */
  fetchError?: string | null;
  /** 看板连接中断时的横幅文字（与外壳心跳一致） */
  disconnectedText?: string | null;
  /** 上一次成功读到数据的时刻（秒），用于 fetchError 横幅 */
  lastDataSec?: number | null;
  /** 第一轮读取还没有数据时，已耗秒数（含页面上的走时） */
  firstPassSec?: number | null;
  /** 本轮读取已进行的秒数（服务端给的值加上页面上的走时） */
  scanSec?: number | null;
}

export interface CiView {
  hasData: boolean;
  clock: string;
  ageSec: number;
  ageBold: boolean;
  ageNote: string;
  scanNote: string;
  /** 页头第二行：运行中、排队中、最长已等待或空 */
  summary: string;
  extras: string[];
  noDataText: string;
  banners: BannerLine[];
  running: JobView[];
  queued: JobView[];
  noRunner: JobView[];
  waiting: JobView[];
  pendingJobs: JobView[];
  pendingRuns: JobView[];
  starting: JobView[];
  pools: PoolView[];
  recentFailed: JobView[];
  recentEnded: JobView[];
  recentPassed: JobView[];
  stuck: JobView[];
  stuckEarliest: string;
  repoNames: string[];
  repoNotes: string[];
}
