import type { Board, Project, Agent } from '../../src/api/types';

/** 发件箱条目（docs/contract/schemas/outbox-item.schema.json）；只写 id 和 text 也行，其余按「等领队空闲」补默认值。 */
type LeadOf = NonNullable<Project['lead']>;
export type OutboxItem = NonNullable<LeadOf['held']>['items'][number];
export type HeldItem = Pick<OutboxItem, 'id' | 'text'> & Partial<OutboxItem>;

function isRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null;
}

const INDEX_RE = /^(0|[1-9]\d*)$/;

/**
 * 按点路径在对象上应用单条 patch。
 * 路径写错、下标越界当场报错（#1916，U·四·S9），不静默新建键、不造带空洞的数组：
 * 数组上只认下标；中间一段的下标必须已存在，最后一段最多等于长度（在末尾追加一项）；
 * 不能穿过字符串、数字这类值往下写；中间一段不存在、下一段却是下标的（以为那里有数组）也报。
 * 中间一段不存在或是 null、下一段不是下标的，照旧新建一层对象（现有场景靠它造整段数据）。
 * 先只读走一遍路径，确认能写再动手，报错时数据不改。
 */
export function applySinglePatch(
  target: Record<string, unknown>,
  path: string,
  value: unknown,
): void {
  const parts = path.split('.');
  const fail = (reason: string): never => {
    throw new Error(`补丁路径 ${path} 写不进去：${reason}`);
  };
  // 只读走一遍：cur 为 undefined 表示从这一段起都是要新建的对象
  let cur: unknown = target;
  for (let i = 0; i < parts.length; i++) {
    const key = parts[i] ?? '';
    const last = i === parts.length - 1;
    const where = parts.slice(0, i).join('.') || '根';
    if (cur === undefined) {
      if (!last && INDEX_RE.test(parts[i + 1] ?? '')) fail(`${parts.slice(0, i + 1).join('.')} 不存在，下一段却是下标 ${parts[i + 1]}`);
      continue;
    }
    if (Array.isArray(cur)) {
      if (!INDEX_RE.test(key)) fail(`${where} 是数组，「${key}」不是下标`);
      const idx = Number(key);
      if (last ? idx > cur.length : idx >= cur.length) fail(`${where} 只有 ${cur.length} 项，下标 ${key} 越界`);
      cur = cur[idx];
    } else if (isRecord(cur)) {
      cur = cur[key];
    } else {
      fail(`${where} 是 ${JSON.stringify(cur)}，不能往下写「${key}」`);
    }
    if (!last && (cur === null || cur === undefined)) {
      if (INDEX_RE.test(parts[i + 1] ?? '')) fail(`${parts.slice(0, i + 1).join('.')} 不存在，下一段却是下标 ${parts[i + 1]}`);
      cur = undefined;
    }
  }

  let curr: Record<string, unknown> = target;
  for (let i = 0; i < parts.length - 1; i++) {
    const p = parts[i] ?? '';
    const existing = curr[p];
    if (isRecord(existing)) {
      curr = existing;
    } else {
      const nextContainer: Record<string, unknown> = {};
      curr[p] = nextContainer;
      curr = nextContainer;
    }
  }
  const lastKey = parts[parts.length - 1];
  if (lastKey !== undefined) {
    curr[lastKey] = value;
  }
}

/**
 * 应用多项 patch 到深拷贝目标
 */
export function applyPatch<T extends Record<string, unknown>>(
  base: T,
  patch?: Record<string, unknown>,
): T {
  const cloned: T = JSON.parse(JSON.stringify(base));
  if (!patch) return cloned;
  for (const [k, v] of Object.entries(patch)) {
    applySinglePatch(cloned, k, v);
  }
  return cloned;
}

/**
 * 帮手：给 Board 添加或更新项目。按生成的类型写，字段写错编译不过。
 */
export function withProject(
  board: Board,
  project: Partial<Project> & { id: string },
): Board {
  const cloned: Board = JSON.parse(JSON.stringify(board));
  if (!cloned.board) {
    return cloned;
  }
  const projects = [...(cloned.board.projects || [])];
  const idx = projects.findIndex((p) => p.id === project.id);
  const targetProject = projects[idx];
  if (idx >= 0 && targetProject) {
    Object.assign(targetProject, project);
  } else {
    const defaultProject: Project = {
      label: project.label || project.id,
      name: project.name || project.id,
      number: project.number || 0,
      focused: project.focused ?? false,
      rows: project.rows || [],
      need: project.need || 0,
      glance: project.glance || {
        open: 0,
        you: 0,
        doing: 0,
        nobody: 0,
        closed_7d: 0,
        groups: {
          you: { items: [], more: 0 },
          doing: { items: [], more: 0 },
          nobody: { items: [], more: 0 },
          closed: { items: [], more: 0 },
        },
      },
      agents: project.agents || 0,
      all_agents: project.all_agents || [],
      lead: project.lead || null,
      lead_conflict: project.lead_conflict || [],
      repo: project.repo ?? null,
      done_log: project.done_log || [],
      done: project.done ?? null,
      total: project.total ?? null,
      batch: project.batch || {},
      summary: project.summary || '',
      last_activity_at: project.last_activity_at ?? null,
      requests: project.requests || {
        present: false,
        error: null,
        stale: false,
        error_since: null,
        updated_at: null,
        lead_pane: null,
        mine: true,
        counts: {
          done: 0,
          doing: 0,
          queued: 0,
          waiting_owner: 0,
          unplanned: 0,
          declined: 0,
        },
        rows: [],
      },
      ...project,
      id: project.id,
    };
    projects.push(defaultProject);
  }
  cloned.board.projects = projects;
  return cloned;
}

/**
 * 帮手：给指定项目添加暂存事项（Held）。按生成的类型写，字段写错编译不过。
 */
export function withHeld(
  board: Board,
  projectId: string,
  item: HeldItem,
): Board {
  const cloned: Board = JSON.parse(JSON.stringify(board));
  const projects = cloned.board?.projects || [];
  const target = projects.find((p) => p.id === projectId);
  if (target) {
    const currentLead = target.lead;
    if (!currentLead) {
      target.lead = {
        pane: 'lead-pane',
        name: 'lead',
        named: true,
        worker: false,
        role: {
          kind: 'lead',
          word: '领队',
        },
        kind: 'lead',
        model: 'Fable',
        model_since: new Date().toISOString(),
        title: '领队',
        brief: '',
        status: 'working',
        label: '',
        needs_you: false,
        decide: false,
        for_seconds: 0,
        exact: false,
        alert: false,
        asked: false,
        tab_label: null,
        waiting_background: 0,
        activity: {
          tool: null,
          what: null,
          tool_seconds: null,
          tool_running: false,
          said: null,
          said_seconds: null,
          read_seconds: null,
        },
        open_asks: 0,
        type: 'item',
        group: 'lead',
        health: {
          seat: { state: 'ok' },
          handoff: { age_seconds: null, behind: null, error: null },
          relays: { stopped: 0, issues: [], woken: [] },
          relay_stops: { stopped: [], held: [] },
          watchdog: { state: 'running' },
          questions: { state: 'current', older_than_chat: null },
          requests: { state: 'current', older_than_chat: null },
          context_used: null,
          problems: [],
          notice: null,
        },
        held: { items: [] },
      };
    }
    const lead = target.lead;
    if (lead) {
      if (!lead.held) {
        lead.held = { items: [] };
      }
      const held = lead.held;
      if (held) {
        if (!held.items) {
          held.items = [];
        }
        const at = item.status_at ?? item.created_at ?? new Date().toISOString();
        const fullItem: OutboxItem = {
          send_id: null,
          question_id: null,
          retry_of: null,
          proof: null,
          screen_tail: null,
          attempts: 0,
          created_at: at,
          ...item,
          project: item.project ?? projectId,
          pane: item.pane ?? lead.pane,
          kind: item.kind ?? 'chat',
          status: item.status ?? 'held_for_idle',
          status_at: at,
        };
        const idx = held.items.findIndex((i) => i.id === item.id);
        const targetItem = held.items[idx];
        if (idx >= 0 && targetItem) {
          Object.assign(targetItem, fullItem);
        } else {
          held.items.push(fullItem);
        }
      }
    }
  }
  return cloned;
}

/**
 * 帮手：给指定项目添加或更新工人（Worker）。按生成的类型写，字段写错编译不过。
 */
export function withWorker(
  board: Board,
  projectId: string,
  worker: Agent,
): Board {
  const cloned: Board = JSON.parse(JSON.stringify(board));
  const projects = cloned.board?.projects || [];
  const target = projects.find((p) => p.id === projectId);
  if (target) {
    if (!target.all_agents) {
      target.all_agents = [];
    }
    const idx = target.all_agents.findIndex((a) => a.name === worker.name);
    const targetWorker = target.all_agents[idx];
    if (idx >= 0 && targetWorker) {
      Object.assign(targetWorker, worker);
    } else {
      target.all_agents.push(worker);
    }
    target.agents = target.all_agents.length;
  }
  return cloned;
}
