/**
 * 首页数据结构与类型定义
 *
 * 不变式：没有类型断言（as const 除外）。
 */

import type { Project, Agent, RequestRow } from '../../model/progress';
import type { ProjectActionSource } from '../../model/counts';

export interface HomeQuestionItem {
  key: string;
  projectId: string;
  projectName: string;
  pane: string;
  fromAt: string | null;
  title: string;
  ask?: unknown;
  dialog?: unknown;
}

export interface HomeActionItem {
  key: string;
  projectId: string;
  projectName: string;
  pane: string;
  saidAt: string | null;
  title: string;
  shownNow?: string;
  next?: string;
  /** 待你决定页里同一条的 key（首页点开落到那一条，#1221）；就是本项的 key */
  inboxKey?: string;
  /** 这一项的来源：你交代的事的一行、领队的「操作」要求、发件箱里不确定或未送达的对话 */
  source?: ProjectActionSource;
  /** 你交代的事里那一行；另外两种来源没有（处理按钮只在待你决定页） */
  row?: RequestRow | null;
  project: Project;
}

export interface HomeDoneItem {
  at: number;
  text: string;
  projectName: string;
}

export interface HomeAnomalyItem {
  key: string;
  text: string;
  projectName: string;
  projectId: string;
  pane: string;
  at: number | null;
  canAskLead: boolean;
  isBlocked: boolean;
}

export interface HomeDoingItem {
  key: string;
  title: string;
  projectName: string;
  projectId: string;
  doersText: string;
}

export interface HomeNextItem {
  key: string;
  text: string;
  ofTitle: string;
  projectName: string;
}

export interface HomeStalledItem {
  key: string;
  title: string;
  why: string;
  projectName: string;
  projectId: string;
}

export interface HomeConfirmItem {
  key: string;
  title: string;
  now: string;
  projectName: string;
  projectId: string;
}

export interface HomeHandlingItem {
  key: string;
  text: string;
  projectName: string;
  by: string;
  notifiedAt: number | null;
}

export interface HomeWorkerItem {
  key: string;
  name: string;
  projectName: string;
  projectId: string;
  role: string;
  forSeconds: number;
  /** 时长起点是否精确；为 false 时时长前写「至少」（#2656） */
  exact: boolean;
  step: string;
  /** 领队给这名工人配的模型名（有则写，B-home-204） */
  model: string | null;
  bucket: string;
  waitsBackground: boolean;
  waitingCount: number;
  rawAgent: Agent;
}

export interface HomeLeadReplyItem {
  key: string;
  projectName: string;
  projectId: string;
  at: number | null;
  text: string;
}

export interface HomeBoardInput {
  done_since?: string | null;
  hb?: {
    data?: {
      done_since?: string;
    };
  };
  projects?: Project[] | null;
  board?: {
    projects?: Project[] | null;
  } | null;
}

