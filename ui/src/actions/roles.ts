import { postJSON } from '../api/client';
import type { ApiRoles } from '../api/gen/actions/roles';
import { makeAction } from './types';

/** apply 的一项：改一个角色（或它的一档）里改过的字段，或把这个角色恢复默认 */
export type RolesChange =
  | {
      role: string;
      risk?: 'high' | 'normal' | 'low';
      agent?: string;
      model?: string;
      effort?: string;
      fallback?: string[];
      reset?: undefined;
    }
  | { role: string; reset: true };

/** 「角色与模型」页唯一的写法（#2676）：全部改动一次写入 */
export interface RolesParams {
  op: 'apply';
  expect_sha256: string;
  changes: RolesChange[];
  [key: string]: unknown;
}

const ROLES_WRITE_TIMEOUT_MS = 25_000;

export const rolesAction = makeAction<RolesParams, ApiRoles>({
  id: 'roles',
  endpoint: '/api/roles',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiRoles>('/api/roles', params, { timeoutMs: ROLES_WRITE_TIMEOUT_MS }),
});

export default rolesAction;
