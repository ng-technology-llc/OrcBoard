/**
 * 「角色与模型」页的改动（#2676）：改了先记在页面里，点一次「应用」整批发一个 apply；离开页面就丢掉。
 * 表在改动期间换了（409 以后重读，或轮询读到别处改过的表）：改动保留，和新表一样的格子去掉。
 * 依据：docs/design/roles-page.md 第 3 节。
 * 不变式：没有类型断言（as const 除外）；一次「应用」只发一个 POST，不自动重发。
 */

import { useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { rolesAction } from '../../actions/roles';
import { ApiError, TimeoutError } from '../../api/client';
import type { ApiRoles } from '../../api/gen/endpoints/roles';
import type { RoleRowView } from './roleView';
import {
  EMPTY_DRAFT,
  buildChanges,
  cellsOf,
  countChanges,
  editCell,
  reconcile,
  roleGroups,
  toggleReset,
  withCells,
  type CellKey,
  type RoleGroup,
} from './rolesDraft';

const ROLES_KEY = ['roles'] as const;

type Conflict = 'none' | 'reloading' | 'reloaded' | 'failed';

function formatApplyError(err: unknown): string {
  if (err instanceof ApiError) return err.message || '操作失败';
  if (err instanceof TimeoutError) return err.message || '请求超时';
  return '网络没有连上';
}

function conflictText(conflict: Conflict, count: number): string {
  if (conflict === 'reloading') return '表已被别处改过，正在重新读取…';
  if (conflict === 'failed') return '表已被别处改过，重新读取失败';
  if (conflict === 'none') return '';
  return count > 0 ? '表已被别处改过，已重新读取；你的改动还在，核对后再点应用' : '表已被别处改过，已重新读取';
}

export function useRolesDraft(data: ApiRoles | undefined, rows: readonly RoleRowView[], locked: boolean) {
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState(EMPTY_DRAFT);
  const [applying, setApplying] = useState(false);
  const [applyError, setApplyError] = useState('');
  const [conflict, setConflict] = useState<Conflict>('none');
  const [seen, setSeen] = useState(data);

  const agents = data?.agents ?? {};
  const groups = rows.flatMap((row) => roleGroups(row, agents));
  const count = countChanges(draft);

  // 读到新的一份表：画之前先把改动对到新表上。没有表的回包（只有 error）不动改动
  if (data?.roles && data !== seen) {
    setSeen(data);
    if (count > 0) {
      setDraft(reconcile(draft, groups, rows.filter((row) => row.isLocal).map((row) => row.key)));
      if (seen?.roles && seen.sha256 !== data.sha256) setConflict('reloaded');
    }
  }

  async function apply(): Promise<void> {
    const changes = buildChanges(draft, groups);
    if (locked || applying || changes.length === 0 || !rolesAction.run) return;
    setApplying(true);
    setApplyError('');
    setConflict('none');
    try {
      const reply = await rolesAction.run({ op: 'apply', expect_sha256: data?.sha256 || 'none', changes });
      await queryClient.cancelQueries({ queryKey: ROLES_KEY });
      // 写缓存和清空改动在同一次更新里，格子不会闪回旧值
      queryClient.setQueryData<ApiRoles>(ROLES_KEY, reply);
      setDraft(EMPTY_DRAFT);
      setConflict('none');
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setConflict('reloading');
        await queryClient.invalidateQueries({ queryKey: ROLES_KEY });
        const state = queryClient.getQueryState<ApiRoles>(ROLES_KEY);
        setConflict(state?.status === 'error' || state?.data?.error ? 'failed' : 'reloaded');
      } else {
        setApplyError(formatApplyError(err));
      }
    } finally {
      setApplying(false);
    }
  }

  return {
    groups,
    count,
    applying,
    applyError,
    // 应用中读到的可能正是自己写进去的表：等结果出来再说是不是别处改的
    conflictText: applying && conflict === 'reloaded' ? '' : conflictText(conflict, count),
    cells: (group: RoleGroup) => cellsOf(group, draft),
    isResetting: (role: string) => draft.resets.includes(role),
    edit: (group: RoleGroup, key: CellKey, value: string) => {
      setApplyError('');
      setDraft((prev) => withCells(prev, group, editCell(group.base, cellsOf(group, prev), key, value, agents)));
    },
    toggleReset: (role: string) => {
      setApplyError('');
      setDraft((prev) => toggleReset(prev, role, groups));
    },
    discard: () => {
      setDraft(EMPTY_DRAFT);
      setApplyError('');
      setConflict('none');
    },
    apply: () => void apply(),
  };
}

export type RolesDraftState = ReturnType<typeof useRolesDraft>;
