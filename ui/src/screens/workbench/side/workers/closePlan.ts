/**
 * 「已完成，待关闭」这一组工人的关窗：从 `/api/resources` 的回包里挑出这些窗格对应的资源项，
 * 连同这一轮检查的标识一起交给 `/api/resources/clean`（后台关窗前要用它核对这一行是不是页面上看到的那一行）。
 * 纯函数，不碰 DOM，不发请求；字段名照 docs/contract/schemas/endpoints/resources.schema.json。
 * 不变式：除 as const 外没有类型断言。
 */

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export interface CloseTarget {
  /** 资源项标识（`worker:<名字>`），关窗要带 */
  id: string;
  /** 这一项属于哪个窗格 */
  pane: string;
}

export interface ClosePlan {
  /** 找得到的那几项，按传进来的窗格顺序 */
  targets: CloseTarget[];
  /** 资源清单里没有的窗格（窗口可能已经关了） */
  missing: string[];
  /** 这一轮检查的标识与时刻：关窗前交给后台核对 */
  checkId: string | null;
  checkedAt: number | null;
}

/** 一项资源是不是这个窗格的可关窗口：种类是 worker 或 terminal，窗格名相同 */
function paneOf(item: Record<string, unknown>): string {
  return typeof item['pane'] === 'string' ? item['pane'] : '';
}

function numberOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

/**
 * 从资源清单里挑出这些窗格对应的可关项。
 * 清单读不出来（回包不是对象、items 不是数组）时，所有窗格都算没找到。
 */
export function closePlanOf(raw: unknown, panes: readonly string[]): ClosePlan {
  const items = isRecord(raw) && Array.isArray(raw['items']) ? raw['items'].filter(isRecord) : [];
  const byPane = new Map<string, string>();
  for (const item of items) {
    const object = item['object'];
    const pane = paneOf(item);
    const id = item['id'];
    if (typeof id !== 'string' || pane === '') continue;
    if (object !== 'worker' && object !== 'terminal') continue;
    if (!byPane.has(pane)) byPane.set(pane, id);
  }
  const targets: CloseTarget[] = [];
  const missing: string[] = [];
  for (const pane of panes) {
    const id = byPane.get(pane);
    if (id === undefined) missing.push(pane);
    else targets.push({ id, pane });
  }
  const checkId = isRecord(raw) && typeof raw['check_id'] === 'string' ? raw['check_id'] : null;
  const checkedAt = isRecord(raw) ? numberOrNull(raw['checked_at']) : null;
  return { targets, missing, checkId, checkedAt };
}

export interface CloseOutcome {
  ok: number;
  failed: number;
  /** 第一句失败原因（没有失败时为空串） */
  firstError: string;
}

/** 关窗回包里的结果条目（`{id, ok, error?}`），没有回包时按全部失败算 */
export function closeOutcomeOf(raw: unknown, total: number): CloseOutcome {
  const results = isRecord(raw) && Array.isArray(raw['results']) ? raw['results'].filter(isRecord) : [];
  let ok = 0;
  let firstError = '';
  for (const r of results) {
    if (r['ok'] === true) {
      ok += 1;
      continue;
    }
    if (firstError === '') {
      const error = r['error'];
      firstError = typeof error === 'string' && error.trim() !== '' ? error.trim() : '后台没有说明原因';
    }
  }
  const failed = Math.max(total - ok, results.length - ok);
  if (failed > 0 && firstError === '') firstError = '后台没有说明原因';
  return { ok, failed, firstError };
}

/** 关完窗口后写在这一块里的那一行结果 */
export function closeResultText(outcome: CloseOutcome): string {
  if (outcome.failed === 0) return `已关闭 ${outcome.ok} 个窗口`;
  if (outcome.ok === 0) return `没有关闭：${outcome.firstError}`;
  return `已关闭 ${outcome.ok} 个，${outcome.failed} 个没有关闭：${outcome.firstError}`;
}
