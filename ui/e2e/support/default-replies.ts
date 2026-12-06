import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { REPO_ROOT } from './contract-ajv';

/**
 * 回包里「什么时候取的、什么时候算的」：载入模块时的现在减 5 分钟。
 * 不写死日期（#1917 S8）：写死的日子一过，就成了「很久以前取的」，和 #1820 的日期炸弹同类。
 */
const RECENTLY = new Date(Date.now() - 5 * 60 * 1000).toISOString();

/**
 * 严格模式下没登记 mockEndpoint 的 GET 接口的默认回复：各自 schema 允许的最空形态（#1204）。
 * 用例用 mockEndpoint 登记了的地址不走这里，以用例的为准。
 */
export const DEFAULT_GET_REPLIES: Record<string, { schema: string; reply: unknown }> = {
  '/api/peek': {
    schema: 'endpoints/peek.schema.json',
    reply: { text: '', reply: null, turns: [], chat: [], source: 'transcript', steps: [], revision: 0 },
  },
  '/api/issues': {
    schema: 'endpoints/issues.schema.json',
    reply: { issues: [] },
  },
  '/api/ci': {
    schema: 'endpoints/ci.schema.json',
    reply: {
      checked_at: null,
      stale: false,
      error: '',
      all_failed: false,
      failed: [],
      limited_until: null,
      waiting_repos: false,
      scanning_seconds: null,
      interval_seconds: 60,
      runners_known: false,
      repos: [],
      pools: [],
      jobless: [],
      recent: [],
    },
  },
  // 首页简报块（#2202）读简报：默认没有事项，块不画、也不发「看过」；要看简报块的用例自己用 mockEndpoint 登记
  '/api/catchup': {
    schema: 'endpoints/catchup.schema.json',
    reply: { items: [], text: '', keys: [], more: 0, problems: [], last_shown_at: null, updated_at: null },
  },
  // 首页那一行（#2026）读存储清理快照：默认是看板从没检查过的样子，那一行不出现
  '/api/resources': {
    schema: 'endpoints/resources.schema.json',
    reply: {
      state: 'idle',
      checked_at: null,
      items: [],
      unchecked: [],
      storage_totals: [],
      error: '',
      audit_seconds: null,
      audit_stages: null,
      clean: null,
    },
  },
  // 「模型用量」（#2285）：默认是两个工具都没装的样子（顶上那一条不出现，#2286）；要看账号的用例自己用 mockEndpoint 登记
  '/api/usage': {
    schema: 'endpoints/usage.schema.json',
    reply: { tools: [], checked_at: null, refreshing: false, refresh_ready_at: null },
  },
  '/api/roles': {
    schema: 'endpoints/roles.schema.json',
    reply: {
      roles: {},
      mode: 'default',
      mode_source: 'default',
      max_working_workers: 72,
      max_working_workers_source: 'local',
      sha256: null,
      fetched_at: RECENTLY,
      last_modified: null,
    },
  },
};

/**
 * 按类型给最空的值；能是 null 的给 null（比如 held），其余按类型给空字符串、0、空数组、空对象。
 * 布尔给 true，不给 false：必填的布尔多是 `ok` 一类，动作回包给 true 才是「做成了」。
 */
function emptyOf(type: unknown): unknown {
  const types = Array.isArray(type) ? type : [type];
  if (types.includes('null')) return null;
  const first = types[0];
  if (first === 'string') return '';
  if (first === 'integer' || first === 'number') return 0;
  if (first === 'boolean') return true;
  if (first === 'array') return [];
  return {};
}

/**
 * 严格模式下 POST 动作的默认回复：按这个动作的格式说明给最空的合格回包（必填项各给一个空值），
 * 格式说明没有必填项时回 { ok: true }（#1204）。
 */
export function defaultPostReply(pathname: string, body: unknown): unknown {
  if (pathname === '/api/auto-notify') {
    const enabled = typeof body === 'object' && body !== null && 'enabled' in body ? body.enabled : false;
    return { enabled: enabled === true };
  }
  if (pathname === '/api/lead-inspect') {
    return { started: true, inspect_status: 'running' };
  }
  if (pathname === '/api/lead-monitor') {
    const b = typeof body === 'object' && body !== null ? body : {};
    const action = 'action' in b && typeof b.action === 'string' ? b.action : undefined;
    const project = 'project' in b && typeof b.project === 'string' ? b.project : undefined;
    const pauseMerge = 'pause_merge' in b && b.pause_merge === true;
    const reasonKey = 'reason_key' in b && typeof b.reason_key === 'string' ? b.reason_key : undefined;
    return {
      ok: true,
      ...(action ? { action } : {}),
      ...(project ? { project } : {}),
      ...(action === 'pause' ? { dispatch_paused: true, merge_paused: pauseMerge } : {}),
      ...(action === 'resume' ? { dispatch_paused: false, merge_paused: false } : {}),
      ...(action === 'ignore' && reasonKey ? { reason_key: reasonKey } : {}),
      ...(action === 'handover' ? { status: 'queued' } : {}),
    };
  }
  const file = join(
    REPO_ROOT,
    'docs/contract/schemas/actions',
    `${pathname.replace('/api/', '').replace(/\//g, '-')}.schema.json`,
  );
  if (!existsSync(file)) return { ok: true };
  const schema: unknown = JSON.parse(readFileSync(file, 'utf8'));
  if (typeof schema !== 'object' || schema === null) return { ok: true };
  const required: unknown = 'required' in schema ? schema.required : undefined;
  const props: unknown = 'properties' in schema ? schema.properties : undefined;
  if (!Array.isArray(required) || required.length === 0 || typeof props !== 'object' || props === null) {
    return { ok: true };
  }
  const defs = new Map<string, unknown>(Object.entries(props));
  const reply: Record<string, unknown> = {};
  for (const key of required) {
    if (typeof key !== 'string') continue;
    const def = defs.get(key);
    reply[key] = typeof def === 'object' && def !== null && 'type' in def ? emptyOf(def.type) : null;
  }
  return reply;
}
