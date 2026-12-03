/**
 * 首页数据清洗与文本排版计算纯函数模块
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import type { Project } from '../../model/progress';
import type { HomeBoardInput } from './home-types';

function isRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null;
}

/**
 * 清除文本中的工单编号 #N，折叠连续空白，去除首尾空白
 */
export function homePlain(text: string | null | undefined): string {
  if (!text) return '';
  return String(text)
    .replace(/#\d+/g, '')
    .replace(/[ \t]{2,}/g, ' ')
    .replace(/^[ \t]+|[ \t]+$/g, '');
}

/**
 * 去除 PR 与工单编号，去除末尾冒号逗号标点
 */
export function homeBare(text: string | null | undefined): string {
  if (!text) return '';
  return homePlain(String(text).replace(/PR\s*#\d+\s*/gi, '')).replace(/[：:，,]\s*$/, '');
}

/**
 * 格式化持续时长（秒转中文）。写法统一到 parts/words/duration.ts（docs/design/copy.md「时间」一节）。
 */
export { formatDuration, waitedSinceText } from '../../parts/words/duration';

/**
 * 获取项目显示名（优先 name，其次 id）
 */
export function getProjectName(p: Project | null | undefined): string {
  if (!p) return '';
  if (isRecord(p)) {
    const rawName = p.name;
    if (typeof rawName === 'string' && rawName.trim()) return rawName.trim();
    const label = p.label;
    if (typeof label === 'string' && label.trim()) return label.trim();
  }
  return p.id || '';
}

/**
 * 提取项目数组，兼容解包层 board.board.projects 与顶层 board.projects
 */
export function extractProjects(board: HomeBoardInput | null | undefined): Project[] {
  if (!board) return [];
  if (Array.isArray(board.projects)) return board.projects;
  if (board.board && Array.isArray(board.board.projects)) return board.board.projects;
  return [];
}

export {
  getHomeQuestionItems,
  getHomeActionItems,
  getHomeAnsweredItems,
  getHomeDoneItems,
  getHomeAnomalies,
  getHomeLeadReplies,
} from './home-data';

export {
  getHomeDoingItems,
  getHomeNextItems,
  getHomeFoldsData,
  getHomeWorkersData,
} from './home-progress-data';

