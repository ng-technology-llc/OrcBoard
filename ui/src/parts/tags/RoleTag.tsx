import type { ReactNode } from 'react';
import {
  type AgentRole,
  type AgentRoleKind,
  type AgentWithRoleLike,
  resolveAgentRole,
  roleTagData,
} from '../../model/agents';
import { spaceText } from '../../model/text';
import './tags.css';

export interface RoleTagProps {
  /** 角色对象或角色种类名 */
  role?: AgentRole | AgentRoleKind | null;
  /** 含有 role 或 name 的 agent 描述对象 */
  agent?: AgentWithRoleLike | null;
  /** Agent 名称（如 lead-alpha、x11、rv1325-2），若未提供 role 则通过名字自动识别 */
  name?: string | null;
  /** 是否展示领队角色标签，默认为 true；设为 false 时领队角色返回 null */
  showLead?: boolean;
  /** 附加 CSS 类名 */
  className?: string;
  /** 自定义子节点文字，不传时默认显示角色的规范词（如「领队」「实现」） */
  children?: ReactNode;
}

function resolveRoleInfo(
  role: AgentRole | AgentRoleKind | null | undefined,
  agent: AgentWithRoleLike | null | undefined,
  name: string | null | undefined,
  children: ReactNode | undefined,
  showLead: boolean,
): { kind: AgentRoleKind; word: string } | null {
  if (role) {
    if (typeof role === 'object') {
      return roleTagData(role, showLead);
    }
    if (typeof role === 'string') {
      if (role === 'lead') { // copy-ok: 角色标识符
        if (!showLead) return null;
        const word = typeof children === 'string' ? children : '领队';
        return { kind: 'lead', word }; // copy-ok: 角色标识符
      }
      if (role === 'worker') {
        const word = typeof children === 'string' ? children : '实现';
        return { kind: 'worker', word };
      }
      if (role === 'reviewer') {
        const word = typeof children === 'string' ? children : '评审';
        return { kind: 'reviewer', word };
      }
      return null;
    }
  }

  if (agent) {
    const data = roleTagData(agent, showLead);
    if (data) return data;
    if (agent.name) {
      const fromName = resolveAgentRole(agent.name);
      return roleTagData(fromName, showLead);
    }
    return null;
  }

  if (name) {
    const fromName = resolveAgentRole(name);
    return roleTagData(fromName, showLead);
  }

  return null;
}

/**
 * 角色标签部件：统一呈现领队、工人与评审各角色标签
 */
export function RoleTag({
  role,
  agent,
  name,
  showLead = true,
  className,
  children,
}: RoleTagProps) {
  const info = resolveRoleInfo(role, agent, name, children, showLead);
  if (!info || !info.word) {
    return null;
  }

  const tagClasses = ['rtag', info.kind, className].filter(Boolean).join(' ');
  const content = children ?? info.word;

  return (
    <span className={tagClasses} data-role-kind={info.kind}>
      {typeof content === 'string' ? spaceText(content) : content}
    </span>
  );
}

export default RoleTag;
