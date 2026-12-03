/**
 * 本地存储键名登记与基础读写
 * 规范：登记 13 个浏览器存储键（旧页面格式）。除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

export const STORAGE_KEYS = {
  LEAD_COMPOSE: 'orcboard.lead-compose.v1',
  UI_RELOAD_DRAFTS: 'orcboard.uiReloadDrafts',
  ANSWER_PICKS: 'orcboard.answerPicks',
  HOME_SEEN: 'orcboard.homeSeen',
  LEAD_SEEN_AT: 'orcboard.leadSeenAt',
  LEAD_THREAD_OPEN: 'orcboard.leadThreadOpen',
  COMPOSE_BATCH: 'orcboard.compose-batch.v1',
  TIDY_BEFORE_SEND: 'orcboard.tidy-before-send',
  LEAD_SEEN: 'orcboard.lead-seen.v1',
  PROJECT_ORDER: 'orcboard.projectOrder',
  PROJECT_SORT_MODE: 'orcboard.projectSortMode',
  ISSUE_FILTERS: 'issueFilters',
  AB_THEME: 'ab-theme',
} as const;

export type StorageKey = (typeof STORAGE_KEYS)[keyof typeof STORAGE_KEYS];

function getLocalStorage(): Storage | null {
  try {
    if (typeof window !== 'undefined' && window.localStorage) return window.localStorage;
  } catch { /* 跨域或沙箱隐私限制 */ }
  return null;
}

function getSessionStorage(): Storage | null {
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) return window.sessionStorage;
  } catch { /* 跨域或沙箱隐私限制 */ }
  return null;
}

export function readStorage(key: string): string | null {
  const s = getLocalStorage();
  if (!s) return null;
  try { return s.getItem(key); } catch { return null; }
}

export function writeStorage(key: string, value: string): void {
  const s = getLocalStorage();
  if (!s) return;
  try { s.setItem(key, value); } catch { /* 空间满或禁用 */ }
}

export function removeStorage(key: string): void {
  const s = getLocalStorage();
  if (!s) return;
  try { s.removeItem(key); } catch { /* 忽略 */ }
}

export function readSessionStorage(key: string): string | null {
  const s = getSessionStorage();
  if (!s) return null;
  try { return s.getItem(key); } catch { return null; }
}

export function writeSessionStorage(key: string, value: string): void {
  const s = getSessionStorage();
  if (!s) return;
  try { s.setItem(key, value); } catch { /* 空间满或禁用 */ }
}

export function removeSessionStorage(key: string): void {
  const s = getSessionStorage();
  if (!s) return;
  try { s.removeItem(key); } catch { /* 忽略 */ }
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v);
}

// 1. orcboard.lead-compose.v1
export interface StoredLeadDraft { text: string; quote?: string; }

export function readLeadComposeStore(): Record<string, StoredLeadDraft> {
  const raw = readStorage(STORAGE_KEYS.LEAD_COMPOSE);
  if (!raw) return {};
  try {
    const p: unknown = JSON.parse(raw);
    if (!isRecord(p)) return {};
    const res: Record<string, StoredLeadDraft> = {};
    for (const [k, v] of Object.entries(p)) {
      if (typeof v === 'string') res[k] = { text: v };
      else if (isRecord(v)) {
        res[k] = { text: typeof v.text === 'string' ? v.text : '', ...(typeof v.quote === 'string' ? { quote: v.quote } : {}) };
      }
    }
    return res;
  } catch { return {}; }
}

export function writeLeadComposeStore(store: Record<string, StoredLeadDraft>): void {
  const clean: Record<string, StoredLeadDraft> = {};
  for (const [k, item] of Object.entries(store)) {
    if (item.text.trim() || (item.quote && item.quote.trim())) clean[k] = item;
  }
  if (Object.keys(clean).length === 0) removeStorage(STORAGE_KEYS.LEAD_COMPOSE);
  else writeStorage(STORAGE_KEYS.LEAD_COMPOSE, JSON.stringify(clean));
}

export function readLeadCompose(pane: string): string | null {
  return pane ? (readLeadComposeStore()[pane]?.text ?? null) : null;
}

export function writeLeadCompose(pane: string, text: string, quote?: string): void {
  if (!pane) return;
  const store = readLeadComposeStore();
  store[pane] = { text, ...(quote ? { quote } : {}) };
  writeLeadComposeStore(store);
}

// 2. orcboard.uiReloadDrafts (sessionStorage)
export interface UiReloadDraftsData {
  draft: Record<string, string>;
  answerInputs: Record<string, string>;
}

export function readUiReloadDrafts(): UiReloadDraftsData | null {
  const raw = readSessionStorage(STORAGE_KEYS.UI_RELOAD_DRAFTS);
  if (!raw) return null;
  try {
    const p: unknown = JSON.parse(raw);
    if (!isRecord(p)) return null;
    const draft: Record<string, string> = {};
    if (isRecord(p.draft)) {
      for (const [k, v] of Object.entries(p.draft)) { if (typeof v === 'string') draft[k] = v; }
    }
    const answerInputs: Record<string, string> = {};
    if (isRecord(p.answerInputs)) {
      for (const [k, v] of Object.entries(p.answerInputs)) { if (typeof v === 'string') answerInputs[k] = v; }
    }
    return { draft, answerInputs };
  } catch { return null; }
}

export function writeUiReloadDrafts(data: UiReloadDraftsData): void {
  writeSessionStorage(STORAGE_KEYS.UI_RELOAD_DRAFTS, JSON.stringify(data));
}

export function removeUiReloadDrafts(): void {
  removeSessionStorage(STORAGE_KEYS.UI_RELOAD_DRAFTS);
}

// 3. orcboard.answerPicks
export function readAnswerPicks(): Record<string, unknown> {
  const raw = readStorage(STORAGE_KEYS.ANSWER_PICKS);
  if (!raw) return {};
  try {
    const p: unknown = JSON.parse(raw);
    return isRecord(p) ? p : {};
  } catch { return {}; }
}

export function writeAnswerPicks(picks: Record<string, unknown>): void {
  writeStorage(STORAGE_KEYS.ANSWER_PICKS, JSON.stringify(picks));
}

export function removeAnswerPicks(): void {
  removeStorage(STORAGE_KEYS.ANSWER_PICKS);
}

// 4. orcboard.homeSeen
export function readHomeSeen(): { at: number } | null {
  const raw = readStorage(STORAGE_KEYS.HOME_SEEN);
  if (!raw) return null;
  try {
    const p: unknown = JSON.parse(raw);
    // 与旧页面 homeSeenRead 一致：Number(at)，数字字符串也认，只认大于 0 的
    if (!isRecord(p)) return null;
    const at = Number(p.at);
    return Number.isFinite(at) && at > 0 ? { at } : null;
  } catch { return null; }
}

export function writeHomeSeen(at = Date.now()): void {
  writeStorage(STORAGE_KEYS.HOME_SEEN, JSON.stringify({ at }));
}

// 5. orcboard.leadSeenAt
export function readLeadSeenAtMap(): Record<string, number> {
  const raw = readStorage(STORAGE_KEYS.LEAD_SEEN_AT);
  if (!raw) return {};
  try {
    const p: unknown = JSON.parse(raw);
    if (!isRecord(p)) return {};
    const res: Record<string, number> = {};
    for (const [k, v] of Object.entries(p)) {
      // 与旧页面 leadSeenGet 一致：Number(值)，数字字符串也认
      const n = typeof v === 'string' && v.trim() === '' ? NaN : Number(v);
      if ((typeof v === 'number' || typeof v === 'string') && Number.isFinite(n)) res[k] = n;
    }
    return res;
  } catch { return {}; }
}

export function readLeadSeenAt(projectId: string): number {
  if (!projectId) return 0;
  const v = readLeadSeenAtMap()[projectId];
  return typeof v === 'number' ? v : 0;
}

export function writeLeadSeenAt(projectId: string, timestamp = Date.now()): void {
  if (!projectId) return;
  const map = readLeadSeenAtMap();
  map[projectId] = timestamp;
  writeStorage(STORAGE_KEYS.LEAD_SEEN_AT, JSON.stringify(map));
}

// 6. orcboard.leadThreadOpen
export function readLeadThreadOpenMap(): Record<string, boolean> {
  const raw = readStorage(STORAGE_KEYS.LEAD_THREAD_OPEN);
  if (!raw || raw === 'true') return {};
  try {
    const p: unknown = JSON.parse(raw);
    if (!isRecord(p)) return {};
    const res: Record<string, boolean> = {};
    for (const [k, v] of Object.entries(p)) res[k] = Boolean(v);
    return res;
  } catch { return {}; }
}

export function readLeadThreadOpen(wsId: string): boolean {
  if (!wsId) return false;
  const raw = readStorage(STORAGE_KEYS.LEAD_THREAD_OPEN);
  if (!raw) return false;
  if (raw === 'true') return true;
  try {
    const p: unknown = JSON.parse(raw);
    if (typeof p === 'boolean') return p;
    if (isRecord(p)) return Boolean(p[wsId]);
    return false;
  } catch { return false; }
}

export function writeLeadThreadOpen(wsId: string, open: boolean): void {
  if (!wsId) return;
  const map = readLeadThreadOpenMap();
  map[wsId] = open;
  writeStorage(STORAGE_KEYS.LEAD_THREAD_OPEN, JSON.stringify(map));
}

// 7. orcboard.compose-batch.v1
export function readComposeBatchMap(): Record<string, string[]> {
  const raw = readStorage(STORAGE_KEYS.COMPOSE_BATCH);
  if (!raw) return {};
  try {
    const p: unknown = JSON.parse(raw);
    if (!isRecord(p)) return {};
    const res: Record<string, string[]> = {};
    for (const [k, arr] of Object.entries(p)) {
      if (Array.isArray(arr)) res[k] = arr.filter((x): x is string => typeof x === 'string' && x.trim().length > 0);
    }
    return res;
  } catch { return {}; }
}

export function readComposeBatch(pane: string): string[] {
  return pane ? (readComposeBatchMap()[pane] ?? []) : [];
}

export function writeComposeBatch(pane: string, lines: string[]): void {
  if (!pane) return;
  const map = readComposeBatchMap();
  const clean = lines.filter((x) => typeof x === 'string' && x.trim().length > 0);
  if (clean.length > 0) map[pane] = clean;
  else delete map[pane];
  if (Object.keys(map).length === 0) removeStorage(STORAGE_KEYS.COMPOSE_BATCH);
  else writeStorage(STORAGE_KEYS.COMPOSE_BATCH, JSON.stringify(map));
}

export function takeComposeBatch(pane: string): string[] {
  if (!pane) return [];
  const map = readComposeBatchMap();
  const lines = map[pane];
  if (!Array.isArray(lines) || lines.length === 0) return [];
  delete map[pane];
  if (Object.keys(map).length === 0) removeStorage(STORAGE_KEYS.COMPOSE_BATCH);
  else writeStorage(STORAGE_KEYS.COMPOSE_BATCH, JSON.stringify(map));
  return lines;
}

// 8. orcboard.tidy-before-send
export function readTidyBeforeSend(): boolean {
  return readStorage(STORAGE_KEYS.TIDY_BEFORE_SEND) === '1';
}

export function writeTidyBeforeSend(on: boolean): void {
  if (on) writeStorage(STORAGE_KEYS.TIDY_BEFORE_SEND, '1');
  else removeStorage(STORAGE_KEYS.TIDY_BEFORE_SEND);
}

// 9. orcboard.lead-seen.v1
export function readLeadSeenMap(): Record<string, string> {
  const raw = readStorage(STORAGE_KEYS.LEAD_SEEN);
  if (!raw) return {};
  try {
    const p: unknown = JSON.parse(raw);
    if (!isRecord(p)) return {};
    const res: Record<string, string> = {};
    for (const [k, v] of Object.entries(p)) { if (typeof v === 'string') res[k] = v; }
    return res;
  } catch { return {}; }
}

export function readLeadSeen(pane: string): string | null {
  return pane ? (readLeadSeenMap()[pane] ?? null) : null;
}

export function writeLeadSeen(pane: string, at: string): void {
  if (!pane || !at) return;
  const map = readLeadSeenMap();
  map[pane] = at;
  writeStorage(STORAGE_KEYS.LEAD_SEEN, JSON.stringify(map));
}

// 10. orcboard.projectOrder
export function readProjectOrder(): string[] | null {
  const raw = readStorage(STORAGE_KEYS.PROJECT_ORDER);
  if (!raw) return null;
  try {
    const p: unknown = JSON.parse(raw);
    if (Array.isArray(p) && p.length > 0 && p.every((x) => typeof x === 'string')) return p;
    return null;
  } catch { return null; }
}

export function writeProjectOrder(order: string[]): void {
  writeStorage(STORAGE_KEYS.PROJECT_ORDER, JSON.stringify(order));
}

// 11. orcboard.projectSortMode
export type ProjectSortMode = 'activity' | 'manual';

export function readProjectSortMode(): ProjectSortMode | null {
  const raw = readStorage(STORAGE_KEYS.PROJECT_SORT_MODE);
  return raw === 'activity' || raw === 'manual' ? raw : null;
}

export function writeProjectSortMode(mode: ProjectSortMode): void {
  writeStorage(STORAGE_KEYS.PROJECT_SORT_MODE, mode);
}

// 12. issueFilters
export function readIssueFilters(): Record<string, unknown> | null {
  const raw = readStorage(STORAGE_KEYS.ISSUE_FILTERS);
  if (!raw) return null;
  try {
    const p: unknown = JSON.parse(raw);
    return isRecord(p) ? p : null;
  } catch { return null; }
}

export function writeIssueFilters(filters: Record<string, unknown>): void {
  writeStorage(STORAGE_KEYS.ISSUE_FILTERS, JSON.stringify(filters));
}

// 13. ab-theme
export type AppTheme = 'light' | 'dark';

export function readAbTheme(): AppTheme | null {
  const raw = readStorage(STORAGE_KEYS.AB_THEME);
  return raw === 'light' || raw === 'dark' ? raw : null;
}

export function writeAbTheme(theme: AppTheme): void {
  writeStorage(STORAGE_KEYS.AB_THEME, theme);
}
