/**
 * 工作台两块之间那条唯一的通道（#1197）。
 *
 * 块之间不互相引用（`Workbench.tsx` 的接口约定），但设计要两块知道同一件事：
 * 提醒条处展开了这张卡时，时间线里只留一行摘要，同一张卡不出现两个可答的输入框
 * （`docs/design/lead-desk.md` :118）。所以卡的数据、处理状态和「哪张卡展开了」都由工作台根
 * 在父层算好，经这个 context 交给两块；时间线那一份另经 props 传（它要按时刻排进记录流）。
 * 不变式：除 as const 外没有类型断言。
 */

import { createContext, useContext } from 'react';
import type { WorkbenchActions, WorkbenchCardsData } from './cards/types';
import type { HandledRecord } from '../../parts/handled/handled';

export interface WorkbenchCardsContext {
  data: WorkbenchCardsData;
  actions: WorkbenchActions;
  /** 正在提醒条处展开的卡（`WaitingCard.key`）；没有展开时是 null */
  expandedKey: string | null;
  setExpandedKey: (key: string | null) => void;
  /** 催领队确认的回显 */
  hasNudgeMessage: boolean;
  /** 看板断线：卡进离线态（禁用选项与发送，卡底写离线提示）。由工作台根读 `useBoard().isDisconnected` 给出 */
  offline: boolean;
}

const EMPTY_DATA: WorkbenchCardsData = {
  waitingCards: [],
  timelineCards: [],
  askingCount: 0,
  actionCount: 0,
  blocked: false,
  pane: '',
  projectName: '',
};

const NOOP: WorkbenchCardsContext = {
  data: EMPTY_DATA,
  actions: { handledActions: new Map<string, HandledRecord>(), onHandled: () => undefined, onUndo: () => undefined },
  expandedKey: null,
  setExpandedKey: () => undefined,
  hasNudgeMessage: false,
  offline: false,
};

export const WorkbenchCardsContextBox = createContext<WorkbenchCardsContext>(NOOP);

export function useWorkbenchCards(): WorkbenchCardsContext {
  return useContext(WorkbenchCardsContextBox);
}
