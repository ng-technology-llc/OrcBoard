import type { HandledRecord } from '../../../parts/handled/handled';
export interface BlockProps {
  ws: string;
}

export interface WorkbenchCardsProps {
  ws: string;
  project: unknown;
  offline?: boolean;
}

export interface WorkbenchActionItem {
  id: string;
  /** 「已处理」的键：与待你决定页同一份（req:<行>、operate:<项目>、held:<条目>），两处共用一条记录 */
  key: string;
  /** 特征（标题加现状），同一个键下内容变了旧的「已处理」不再盖住（parts/handled） */
  sig: string;
  /** 能否点「已处理」：发件箱里的话不能，走发件箱自己的按钮（#1425） */
  handleable: boolean;
  title: string;
  now?: string;
  next?: string;
  waitingQuestion?: string;
  lines?: string[];
  since?: string | null;
}

export type WaitingCardKind = 'ask' | 'dialog' | 'action';

export interface WaitingCard {
  kind: WaitingCardKind;
  key: string;
  title: string;
  prefix: string;
  ask?: unknown;
  dialog?: unknown;
  action?: WorkbenchActionItem;
  order?: number;
  /** 领队提这道题的时刻（ISO）。时间线按它把卡插到那个时间点上（#697、#1197） */
  at?: string | null;
}

/**
 * 工作台两块（对话时间线、答题卡块）共用的卡数据与画法（#1197）。
 * 两块住在各自的目录里、互不引用，所以共用的东西放这里，由两块各自 import。
 * `cards()` 算出有哪些卡、`renderCard()` 画一张，块的挂点由调用方自己给。
 */
export interface WorkbenchCardsData {
  waitingCards: WaitingCard[];
  timelineCards: WaitingCard[];
  askingCount: number;
  actionCount: number;
  blocked: boolean;
  pane: string;
  projectName: string;
}

export interface WorkbenchActions {
  /** 「已处理」的记录，与待你决定页同一份（parts/handled） */
  handledActions: ReadonlyMap<string, HandledRecord>;
  onHandled: (key: string, sig: string) => void;
  onUndo: (key: string) => void;
}

export interface CardRenderOptions {
  /** 时间线里的一张卡：已在提醒条处展开时只留一行摘要（docs/design/lead-desk.md :118） */
  summarized?: boolean;
  onSummarizeClick?: () => void;
}
