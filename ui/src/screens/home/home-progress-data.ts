/**
 * 首页进行中任务、折叠项与工人数据提取纯函数模块
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { Progress, waitsBackground } from '../../model/progress';
import { exactOf } from '../../parts/worker-row/format';
import type {
  HomeDoingItem,
  HomeNextItem,
  HomeStalledItem,
  HomeConfirmItem,
  HomeHandlingItem,
  HomeWorkerItem,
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
 * 提取进行中的工作任务
 */
export function getHomeDoingItems(board: HomeBoardInput | null | undefined): HomeDoingItem[] {
  const projects = extractProjects(board);
  if (projects.length === 0) return [];
  const out: HomeDoingItem[] = [];

  for (const p of projects) {
    if (!p || !p.lead) continue;
    const reqs = Progress.requests(p);
    const list = [...reqs.segments.doing, ...reqs.direct];
    const projName = getProjectName(p);

    for (const it of list) {
      const seen = new Map<string, string>();
      for (const d of it.doers || []) {
        if (!seen.has(d.name)) seen.set(d.name, d.stage);
      }
      const doersText = [...seen.entries()].map(([name, stage]) => `${name} ${stage}`).join('，');
      out.push({
        key: `doing:${p.id}:${it.id}`,
        title: homePlain(it.title),
        projectName: projName,
        projectId: p.id,
        doersText,
      });
    }
  }

  return out;
}

/**
 * 提取接下来要办的事项
 */
export function getHomeNextItems(
  board: HomeBoardInput | null | undefined,
): HomeNextItem[] {
  const projects = extractProjects(board);
  if (projects.length === 0) return [];
  const out: HomeNextItem[] = [];

  for (const p of projects) {
    if (!p || !p.lead) continue;
    const reqs = Progress.requests(p);
    const projName = getProjectName(p);

    for (const it of reqs.segments.doing) {
      if (it.r && isRecord(it.r) && typeof it.r.next === 'string' && it.r.next.trim()) {
        out.push({
          key: `next:${p.id}:${it.id}`,
          text: homePlain(it.r.next),
          ofTitle: homePlain(it.title),
          projectName: projName,
        });
      }
    }

    for (const it of reqs.segments.queued) {
      const rNext = it.r && isRecord(it.r) && typeof it.r.next === 'string' ? it.r.next : '';
      const text = rNext || (it.after?.title ? `排在「${it.after.title}」之后` : '');
      if (text) {
        out.push({
          key: `next:${p.id}:${it.id}`,
          text: homePlain(text),
          ofTitle: homePlain(it.title),
          projectName: projName,
        });
      }
    }
  }

  return out;
}

/**
 * 提取暂无工人、待领队确认、有人处理的异常等折叠行
 */
export function getHomeFoldsData(board: HomeBoardInput | null | undefined): {
  stalled: HomeStalledItem[];
  confirm: HomeConfirmItem[];
  handling: HomeHandlingItem[];
} {
  const stalled: HomeStalledItem[] = [];
  const confirm: HomeConfirmItem[] = [];
  const handling: HomeHandlingItem[] = [];

  const projects = extractProjects(board);
  if (projects.length === 0) {
    return { stalled, confirm, handling };
  }

  for (const p of projects) {
    if (!p || !p.lead) continue;
    const reqs = Progress.requests(p);
    const anoms = Progress.anomalies(p);
    const projName = getProjectName(p);

    for (const it of reqs.segments.stalled) {
      stalled.push({
        key: `stalled:${p.id}:${it.id}`,
        title: homePlain(it.title),
        why: homeBare(it.why || ''),
        projectName: projName,
        projectId: p.id,
      });
    }

    for (const it of reqs.segments.confirm) {
      confirm.push({
        key: `confirm:${p.id}:${it.id}`,
        title: homePlain(it.title),
        now: homeBare(it.now || ''),
        projectName: projName,
        projectId: p.id,
      });
    }

    for (const e of anoms.handling) {
      handling.push({
        key: `handling:${p.id}:${e.text}`,
        text: homeBare(e.text),
        projectName: projName,
        by: homePlain(e.by || '已自动通知领队'),
        notifiedAt: e.notifiedAt ? e.notifiedAt * 1000 : null,
      });
    }
  }

  return { stalled, confirm, handling };
}

/**
 * 提取工人列表（工作中的逐个列出，非工作中的按 bucket 归类）
 */
export function getHomeWorkersData(board: HomeBoardInput | null | undefined): {
  working: HomeWorkerItem[];
  byBucket: Record<string, HomeWorkerItem[]>;
  total: number;
} {
  const working: HomeWorkerItem[] = [];
  const byBucket: Record<string, HomeWorkerItem[]> = {};
  let total = 0;

  const projects = extractProjects(board);
  if (projects.length === 0) {
    return { working, byBucket, total };
  }

  for (const p of projects) {
    if (!p) continue;
    const places = Progress.workerPlaces(p);
    const projName = getProjectName(p);

    for (const row of places.list) {
      total += 1;
      const isW = row.bucket === '工作中';
      const item: HomeWorkerItem = {
        key: `ag:${row.a.pane || row.a.name}`,
        name: row.a.name,
        projectName: projName,
        projectId: p.id,
        role: row.a.role?.word || '工人',
        forSeconds: row.a.for_seconds || 0,
        exact: exactOf(row.a) !== false,
        // 模型名写在工人行里（B-home-204）
        model: typeof row.a.model === 'string' ? row.a.model : null,
        step: homeBare(row.why),
        bucket: row.bucket,
        waitsBackground: Boolean(waitsBackground(row.a)),
        waitingCount: Number(row.a.waiting_background) || 0,
        rawAgent: row.a,
      };

      if (isW) {
        working.push(item);
      } else {
        const bucketList = byBucket[row.bucket];
        if (bucketList) {
          bucketList.push(item);
        } else {
          byBucket[row.bucket] = [item];
        }
      }
    }
  }

  return { working, byBucket, total };
}
