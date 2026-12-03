/**
 * CI 队列的运行器池：台数、在线统计、状态行与池内说明。
 * 依据：docs/design/ci-queue.md「各运行器池」。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { MachineItem, PoolItem } from '../../api/gen/endpoints/ci';
import type { PoolLine, PoolView } from './types';

/* ---------- 池 ---------- */

function machineLine(m: MachineItem): PoolLine {
  const idle = Math.max(0, m.total - m.busy - m.offline);
  const parts: string[] = [];
  if (m.busy > 0) parts.push(`运行中 ${m.busy}`);
  if (idle > 0) parts.push(`空闲 ${idle}`);
  if (m.offline > 0) parts.push(`离线 ${m.offline}`);
  const detail = parts.length > 0 ? `（${parts.join('、')}）` : '';
  const mark = m.busy > 0 ? '✻' : m.offline > 0 ? '▲' : '–';
  const tone = m.busy > 0 ? 'doing' : m.offline > 0 ? 'amber' : 'end';
  return { mark, tone, text: `${m.name} · ${m.total} 台${detail}` };
}

export function poolView(pool: PoolItem, queuedInPool: number, runnersListed: boolean): PoolView {
  const r = pool.runners ?? { total: 0, busy: 0, offline: 0 };
  const runnersKnown = runnersListed;
  const label = pool.key === 'other' ? '其他标签' : pool.label;
  const online = Math.max(0, r.total - r.offline);
  const idle = Math.max(0, r.total - r.busy - r.offline);
  const allOffline = runnersKnown && r.total > 0 && r.offline >= r.total;
  const machines = r.machines ?? [];
  const lines: PoolLine[] = [];
  if (runnersKnown && machines.length > 1) {
    for (const m of machines) lines.push(machineLine(m));
  } else {
    if (r.busy > 0) lines.push({ mark: '✻', tone: 'doing', text: `✻ 运行中 · ${r.busy} 台` });
    if (idle > 0) lines.push({ mark: '–', tone: 'end', text: `– 空闲 · ${idle} 台` });
    if (r.offline > 0 && !allOffline) lines.push({ mark: '▲', tone: 'amber', text: `▲ 离线 · ${r.offline} 台` });
  }
  const notes: string[] = [];
  if (!runnersKnown) {
    notes.push('运行器列表暂无数据');
  } else if (allOffline) {
    notes.push(
      queuedInPool > 0
        ? `▲ 运行器全部离线 · 排队中的 ${queuedInPool} 项要等运行器上线才会启动`
        : '▲ 运行器全部离线 · 新任务要等运行器上线才会启动',
    );
  }
  const untracked = pool.untracked_busy ?? 0;
  if (untracked > 0) notes.push(`其中 ${untracked} 个工作中的运行器，对应的任务不在本页的列表里`);
  return {
    key: pool.key,
    label,
    runnersKnown,
    total: r.total,
    online,
    busy: r.busy,
    idle,
    offline: r.offline,
    allOffline,
    untracked,
    queuedCount: queuedInPool,
    headline: runnersKnown ? `${online} / ${r.total} 台在线` : '',
    lines,
    notes,
  };
}
