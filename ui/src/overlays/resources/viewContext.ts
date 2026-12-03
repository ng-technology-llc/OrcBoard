/**
 * 存储清理画面各块共用的上下文：数据、锁、勾选、确认。
 * 不变式：没有类型断言（as const 除外）。
 */

import { createContext, useContext } from 'react';
import type { Panel } from './useResourcesPanel';
import type { CleanResult, Parts, ResItem } from './resourcesModel';

export type Confirm = { kind: 'pick' } | { kind: 'one'; id: string };

export function confirmKey(c: Confirm): string {
  return c.kind === 'one' ? `one:${c.id}` : c.kind;
}

export interface View {
  panel: Panel;
  parts: Parts;
  /** 检查或清理在跑（或这个页面的请求还没回来）：按钮和复选框停用 */
  locked: boolean;
  /** 远程、断线：按钮出现但停用 */
  blocked: boolean;
  /** 清理按钮、复选框可以出现（出错、列表失效时一个都不出现） */
  actionsOn: boolean;
  selected: ReadonlySet<string>;
  setPicked: (ids: readonly string[], on: boolean) => void;
  confirm: Confirm | null;
  openConfirm: (c: Confirm) => void;
  cancelConfirm: () => void;
  runConfirm: () => void;
  results: ReadonlyMap<string, CleanResult>;
  /** 服务端正在处理的那一项 */
  currentId: string;
  trigger: (key: string) => (el: HTMLElement | null) => void;
  isOpenGroup: (key: string) => boolean;
  toggleGroup: (key: string) => void;
  picked: readonly ResItem[];
}

export const ViewContext = createContext<View | null>(null);

export function useView(): View {
  const v = useContext(ViewContext);
  if (!v) throw new Error('存储清理画面的部件必须放在 ViewContext 里');
  return v;
}
