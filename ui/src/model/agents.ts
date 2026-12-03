export type AgentRoleKind = 'lead' | 'worker' | 'reviewer' | 'process'; // copy-ok: 角色标识符

export interface AgentRole {
  kind: AgentRoleKind;
  word: string | null;
}

export interface AgentRoleEntry {
  role: string;
  kind: AgentRoleKind;
  word: string | null;
  prefixes: readonly string[];
}

/**
 * Agent 种类表：加一种只加一行
 * 对应 common/names.py _ROLE_TAGS 与 _LEGACY_PREFIX_ROLES
 */
export const AGENT_ROLES: readonly AgentRoleEntry[] = [
  { role: 'lead', kind: 'lead', word: '领队', prefixes: ['lead'] }, // copy-ok: 角色标识符
  { role: 'implement', kind: 'worker', word: '实现', prefixes: ['x', 'c'] },
  { role: 'test-writer', kind: 'worker', word: '测试', prefixes: ['tw', 't'] },
  { role: 'fixer', kind: 'worker', word: '修复', prefixes: ['fx', 'f'] },
  { role: 'merge-main', kind: 'worker', word: '合并', prefixes: ['m'] },
  { role: 'review', kind: 'reviewer', word: '评审', prefixes: ['rv', 'r'] },
  { role: 'plan-review', kind: 'reviewer', word: '计划评审', prefixes: ['p'] },
  { role: 'judge', kind: 'reviewer', word: '评判', prefixes: ['j'] },
  { role: 'research', kind: 'worker', word: '调研', prefixes: ['s'] },
  { role: 'plan', kind: 'worker', word: '计划', prefixes: ['n'] },
  { role: 'prod-evidence', kind: 'worker', word: '取证', prefixes: ['e'] },
  { role: 'relay', kind: 'process', word: null, prefixes: ['q'] },
] as const;

const WORKER_NAME_RE = /^(?:[a-z]+-)?([a-z]+)(\d+)(?:-\d+|[b-z])?$/;
const OLD_LEAD_SUFFIX_RE = /-old\d*$/;

/**
 * 判断是否为当前领队名称（排除 -old 后缀）
 */
export function isLeadName(name: string | null | undefined): boolean {
  if (!name) return false;
  const trimmed = name.trim();
  return trimmed.startsWith('lead-') && !OLD_LEAD_SUFFIX_RE.test(trimmed);
}

/**
 * 解析 agent 名称对应的角色信息
 */
export function resolveAgentRole(
  name: string | null | undefined,
  named = true,
  inferredRole?: string | null,
): AgentRole | null {
  if (!named || !name) return null;
  const trimmed = name.trim();

  if (isLeadName(trimmed)) {
    return { kind: 'lead', word: '领队' }; // copy-ok: 角色标识符
  }

  const match = WORKER_NAME_RE.exec(trimmed);
  if (match) {
    const prefix = match[1];
    if (prefix) {
      for (const entry of AGENT_ROLES) {
        if (entry.prefixes.includes(prefix)) {
          if (entry.kind === 'process') return null;
          return { kind: entry.kind, word: entry.word };
        }
      }
    }
  }

  if (inferredRole === 'implement') {
    return { kind: 'worker', word: '实现' };
  }
  if (inferredRole === 'review') {
    return { kind: 'reviewer', word: '评审' };
  }

  return null;
}

export interface AgentWithRoleLike {
  role?: AgentRole | null;
  name?: string | null;
}

/**
 * 提取角色标签数据（供通用 Tag 渲染纯函数或部件使用）
 */
export function roleTagData(
  agentOrRole: AgentWithRoleLike | AgentRole | null | undefined,
  showLead = true,
): { kind: AgentRoleKind; word: string } | null {
  if (!agentOrRole) return null;

  let r: AgentRole | null | undefined;
  if ('role' in agentOrRole) {
    r = agentOrRole.role;
  } else if ('kind' in agentOrRole) {
    r = agentOrRole;
  }

  if (!r || !r.kind || !r.word) return null;
  if (!showLead && r.kind === 'lead') return null; // copy-ok: 角色标识符
  return { kind: r.kind, word: r.word };
}
