/**
 * 待你决定排版模式计算（纯函数）
 *
 * 规范：样稿 A（#1621 方案 2.4、#1651）：
 * - < 1024：一栏，焦点卡在上，卡下「其余 N 个问题」清单
 * - >= 1024：两栏，左列清单（320–380）、右列详情（最宽 720）；再宽也不加栏
 *
 * 不变式：除 as const 外没有类型断言。文件不超过 400 行。
 */

export type InboxLayoutMode = '1-col' | '2-col';

/** 从这个宽度起是清单加详情两栏（和外壳换侧栏是同一个分界） */
export const INBOX_TWO_COL_MIN = 1024;

export function getInboxLayoutMode(width: number): InboxLayoutMode {
  return width < INBOX_TWO_COL_MIN ? '1-col' : '2-col';
}
