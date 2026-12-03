/**
 * 待你决定：待查看与搁置提取（纯函数）
 *
 * 规范：照 docs/design/inbox.md：
 * - 待查看：领队已回复无需回答的事项。
 * - 搁置：超过 12 小时未处理事项。
 * - 不变式：除 as const 外没有类型断言。文件不超过 400 行。
 */

import type { Board, Lead } from '../../api/gen/board';
import { isGlanceProject } from '../../model/counts';
import { isRecord, boolField } from './inboxFields';

export interface InboxGlanceItem {
  key: string;
  projectId: string;
  projectName: string;
  said: string;
  lead?: Lead | null;
}

export function extractInboxGlances(
  boardInput?: Board | null,
  activeProjectIds?: Set<string>,
): InboxGlanceItem[] {
  if (!boardInput || !boardInput.board || !Array.isArray(boardInput.board.projects)) {
    return [];
  }
  const active = activeProjectIds ?? new Set<string>();
  const out: InboxGlanceItem[] = [];

  for (const p of boardInput.board.projects) {
    const projectId = p.id || '';
    if (!isGlanceProject(p) || active.has(projectId)) continue;
    const projectName = p.name || p.label || '未命名项目';
    const lead = p.lead;
    const said =
      lead?.activity?.said ||
      lead?.operate?.said ||
      (lead?.title && lead.title !== lead.terminal_title ? lead.title : '') ||
      '领队已回复，无需回答';
    out.push({
      key: `glance:${projectId}`,
      projectId,
      projectName,
      said,
      lead,
    });
  }

  return out;
}

export function extractInboxShelved(boardInput?: Board | null): number {
  if (!boardInput || !boardInput.board || !Array.isArray(boardInput.board.projects)) {
    return 0;
  }
  let count = 0;
  for (const p of boardInput.board.projects) {
    if (p.lead && boolField(p.lead, 'shelved')) count++;
    if (Array.isArray(p.rows)) {
      for (const r of p.rows) {
        if (isRecord(r) && boolField(r, 'shelved')) count++;
      }
    }
  }
  return count;
}
