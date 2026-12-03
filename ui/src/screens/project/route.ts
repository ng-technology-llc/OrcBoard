/**
 * 项目页路由：`#<ws>` 或 `#<ws>/<行>`。
 * 一级地址是其它画面的（首页、收件、领队、工作台、工单、CI、角色）不归项目页，返回 null。
 * 拿掉的成果页的旧一级地址也留在这里：它由外壳路由改写到工单页（#2011），不能先被当成项目编号。
 * 不变式：没有类型断言（as const 除外）。
 */

const RESERVED_HEADS: ReadonlySet<string> = new Set([
  'home',
  'inbox',
  'leads',
  'workbench',
  'workbench-probe',
  'issues',
  'ci',
  'outcomes',
  'roles',
]);

export interface ProjectRoute {
  ws: string;
  row?: string;
}

/** 旧页面任务行的键前缀（`#w1/item:it-w1-1` 的写法） */
const TASK_KEY_PREFIX = 'item:';

/**
 * 地址里的行段换成工单进度能展开的那一行（#1192，D-6）。
 *
 * 旧地址有两种写法：行号（`#w1/601`），和旧页面的任务编号（`#w1/it-w1-1`，也可能带旧的 `item:` 前缀）。
 * 工单进度按行号展开，所以任务编号要先换回它对应的工单号；换不出来（不是行号、也找不到这条任务）时不展开，
 * 和以前一样只显示项目页。
 */
export function ledgerRowOf(
  row: string | undefined,
  tasks: readonly { id: string; number?: number | null }[],
): string | undefined {
  if (!row) return undefined;
  if (/^\d+$/.test(row)) return row;
  // 先按原样的编号找（有的行 id 本身就带 item: 前缀），再把旧前缀去掉找一次
  const found =
    tasks.find((t) => t.id === row) ??
    (row.startsWith(TASK_KEY_PREFIX) ? tasks.find((t) => t.id === row.slice(TASK_KEY_PREFIX.length)) : undefined);
  const number = found?.number;
  return typeof number === 'number' ? String(number) : undefined;
}

function decodeSegment(raw: string): string {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

export function parseProjectPath(path: string): ProjectRoute | null {
  const withoutQuery = path.replace(/^[#/]+/, '').split('?')[0] ?? '';
  const segments = withoutQuery.split('/').filter(Boolean);
  const head = segments[0];
  if (!head || RESERVED_HEADS.has(head)) return null;
  const ws = decodeSegment(head);
  const rowSegment = segments[1];
  return rowSegment ? { ws, row: decodeSegment(rowSegment) } : { ws };
}
