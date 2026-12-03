/**
 * CI 队列的文字与时间格式（纯函数，不依赖组件）
 * 依据：docs/design/ci-queue.md「页面内容」「用语」。
 * 不变式：没有类型断言（as const 除外）。
 */

import { ago, clock } from '../../model/time';

/** 把秒级时间戳格式化为本地时间 HH:MM:SS（跨天带日期、跨年带年份） */
export function hmsOf(epochSec: number, nowSec?: number): string {
  return clock(epochSec, nowSec, { seconds: true });
}

/** 把 ISO 或秒级时间格式化为本地时刻（同一天 HH:MM，跨天 M月D日 HH:MM，跨年加年份） */
export function mdHmOf(input: string | number | null | undefined, nowSec?: number): string {
  return clock(input, nowSec);
}

/** 把 ISO 或秒级时间格式化为 HH:MM:SS（跨天带日期、跨年带年份） */
export function hmsOfInput(input: string | number | null | undefined, nowSec?: number): string {
  return clock(input, nowSec, { seconds: true });
}

/** 时长：不到 1 分钟 / N 分钟 / N 小时 M 分钟 */
export function durationText(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  if (s < 60) return '不到 1 分钟';
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} 分钟`;
  const h = Math.floor(m / 60);
  const rem = m % 60;
  return rem > 0 ? `${h} 小时 ${rem} 分钟` : `${h} 小时`;
}

/** 已等待：不足 1 分钟写「已等待不到 1 分钟」，前后都不加空格（#589） */
export function waitedText(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  if (s < 60) return '已等待不到 1 分钟';
  return `已等待 ${durationText(s)}`;
}

/** 已运行：与已等待同样的口径 */
export function runningText(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  if (s < 60) return '已运行不到 1 分钟';
  return `已运行 ${durationText(s)}`;
}

/** 本轮读取已进行的时长：1 分 10 秒 / 45 秒 */
export function scanText(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return m > 0 ? `${m} 分 ${r} 秒` : `${r} 秒`;
}

/**
 * 已过去的秒数换算成相对时间：全站统一用 model/time 的 ago（刚刚 / N 分钟前 / N 小时前 / N 天前）。
 * 不直接把秒数当入参传给 ago：ago 对小于一年的数字会当成相对秒数、对更大的数字会当成时间戳，
 * 这里一律换成「现在减去秒数」的时刻再传，结果不受这个分支影响。
 */
function agoOfSeconds(sec: number, nowMs: number): string {
  const s = Math.max(0, Math.floor(sec));
  return ago(new Date(nowMs - s * 1000), nowMs);
}

/** 相对时长：不到 60 秒写 N 秒前，60 秒起换算成分钟、小时、天（页头「N 秒前」用） */
export function secondsAgoText(sec: number, nowMs: number = Date.now()): string {
  const s = Math.max(0, Math.floor(sec));
  if (s < 60) return `${s} 秒前`;
  return agoOfSeconds(s, nowMs);
}

/** 仓库短名：ng-technology-llc/OrcBoard → orcboard */
export function shortRepo(repo: string | null | undefined): string {
  if (!repo) return '';
  const i = repo.lastIndexOf('/');
  return i >= 0 ? repo.slice(i + 1) : repo;
}

/** 「N 分钟前」（完成时刻）：与全站 ago 同一口径，不到 60 秒写刚刚 */
export function minutesAgoText(sec: number, nowMs: number = Date.now()): string {
  return agoOfSeconds(sec, nowMs);
}
