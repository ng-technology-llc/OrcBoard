/**
 * 时长写法（docs/design/copy.md「时间」一节）：一个事项等了多久，全站只用这一个函数写。
 *
 * - 一个单位写全称：「5 分钟」「2 小时」「3 天」；不足 1 分钟写「不到 1 分钟」。
 * - 两个单位连写用短式：「1 小时 5 分」「3 天 4 小时」。
 * - 首页、待你决定、项目页领队行都用它，别再各留一套。
 *
 * 不变式：没有类型断言（as const 除外）。
 */

/** 把秒数写成页面上的时长 */
export function formatDuration(seconds: number | null | undefined): string {
  const raw = Number(seconds);
  const total = Number.isFinite(raw) ? Math.max(0, Math.floor(raw)) : 0;
  if (total < 60) return '不到 1 分钟';
  const minutes = Math.floor(total / 60);
  if (minutes < 60) return `${minutes} 分钟`;
  const hours = Math.floor(minutes / 60);
  const restMinutes = minutes % 60;
  if (hours < 24) {
    return restMinutes > 0 ? `${hours} 小时 ${restMinutes} 分` : `${hours} 小时`;
  }
  const days = Math.floor(hours / 24);
  const restHours = hours % 24;
  return restHours > 0 ? `${days} 天 ${restHours} 小时` : `${days} 天`;
}

/**
 * 一个事项已经等了多久：只由这个事项自己的时刻决定，没有时刻就写空（调用方只写项目名）。
 * 时刻比现在还晚（时钟偏差）时按「不到 1 分钟」算，不写负数。
 */
export function waitedSinceText(
  at: string | null | undefined,
  nowMs: number = Date.now(),
): string {
  if (!at) return '';
  const t = Date.parse(at);
  if (!Number.isFinite(t)) return '';
  return formatDuration(Math.max(0, Math.floor((nowMs - t) / 1000)));
}
