export type TimeInput = number | string | Date | null | undefined;

const pad2 = (n: number): string => String(n).padStart(2, '0');

/**
 * 将各类入参（epoch 秒、epoch 毫秒、ISO 字符串、Date）统一解析为 Date 对象
 */
export function parseDate(input: TimeInput): Date | null {
  if (input == null || input === '') return null;
  if (input instanceof Date) {
    return Number.isNaN(input.getTime()) ? null : input;
  }
  if (typeof input === 'number') {
    if (!Number.isFinite(input)) return null;
    const ms = input < 1e11 ? input * 1000 : input;
    const d = new Date(ms);
    return Number.isNaN(d.getTime()) ? null : d;
  }
  if (typeof input === 'string') {
    const trimmed = input.trim();
    if (!trimmed) return null;
    if (/^\d+(\.\d+)?$/.test(trimmed)) {
      const num = Number(trimmed);
      if (Number.isFinite(num)) {
        const ms = num < 1e11 ? num * 1000 : num;
        const d = new Date(ms);
        return Number.isNaN(d.getTime()) ? null : d;
      }
    }
    const d = new Date(trimmed);
    return Number.isNaN(d.getTime()) ? null : d;
  }
  return null;
}

/**
 * 格式化时刻：同一天 HH:MM（seconds 为真时 HH:MM:SS），同一年跨天 M月D日 HH:MM，跨年 YYYY年M月D日 HH:MM
 * 按本地时区日历日比较，不强行依赖当前真实时钟（可传入 nowInput）
 */
export function clock(ts: TimeInput, nowInput?: TimeInput, opts?: { seconds?: boolean }): string {
  const d = parseDate(ts);
  if (!d) return '';
  const now = parseDate(nowInput) ?? new Date();

  const y = d.getFullYear();
  const m = d.getMonth() + 1;
  const day = d.getDate();
  const hh = pad2(d.getHours());
  const mm = pad2(d.getMinutes());
  const time = opts?.seconds ? `${hh}:${mm}:${pad2(d.getSeconds())}` : `${hh}:${mm}`;

  const nowY = now.getFullYear();
  const nowM = now.getMonth() + 1;
  const nowDay = now.getDate();

  if (y === nowY && m === nowM && day === nowDay) {
    return time;
  }
  if (y === nowY) {
    return `${m}月${day}日 ${time}`;
  }
  return `${y}年${m}月${day}日 ${time}`;
}

/**
 * 相对时长描述（几分钟前、几小时前、几天前、刚刚）
 * 支持入参为目标时间点或已流逝的相对秒数
 */
export function ago(ts: TimeInput, nowInput?: TimeInput): string {
  if (ts == null || ts === '') return '';

  let diffSec: number;
  if (typeof ts === 'number' && ts < 3600 * 24 * 365 && nowInput === undefined) {
    diffSec = Math.max(0, Math.floor(ts));
  } else {
    const d = parseDate(ts);
    if (!d) return '';
    const now = parseDate(nowInput) ?? new Date();
    diffSec = Math.max(0, Math.floor((now.getTime() - d.getTime()) / 1000));
  }

  const m = Math.floor(diffSec / 60);
  const h = Math.floor(m / 60);
  const d = Math.floor(h / 24);

  if (diffSec < 60) return '刚刚';
  if (d > 0) return `${d} 天前`;
  if (h > 0) return `${h} 小时前`;
  return `${m} 分钟前`;
}
