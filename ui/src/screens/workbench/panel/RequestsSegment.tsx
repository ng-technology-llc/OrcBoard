/**
 * 「工人和需求」面板的「需求」段（#1642）：
 * 新动态一行 → 待你回答 N 个问题（点一题回到提醒条那张卡）、已回答／不回答 → 待办 N 项（带跟进）
 * → 进行中（露 4 项加「其余 N 项」，点一项原位展开明细和「跟进」）→ 接下来 → 其余各段折起 → 本项目的工单。
 * 内容组件沿用 side/status、side/requests，本段只排先后。
 * 不变式：除 as const 外没有类型断言。
 */

import type { JSX } from 'react';
import type { Project } from '../../../api/types';
import { SinceSection } from '../side/status/SinceSection';
import { YouSection } from '../side/status/YouSection';
import { AsksNext, IssuesLink } from '../side/status/AsksSection';
import { RequestsPanelPart } from '../side/requests/RequestsBlock';

type LeadAsk = NonNullable<NonNullable<NonNullable<Project['lead']>['report']>['asks']>[number]; // copy-ok: 接口字段名

export interface RequestsSegmentProps {
  project?: Project;
  ws: string;
  offline: boolean;
  /** 点了待答的一题 */
  onPickAsk: (ask: LeadAsk) => void;
  /** 点了新动态里的「新增异常 N 处」：异常在「工人」段 */
  onJumpToAnoms: () => void;
}

export function RequestsSegment({ project, ws, offline, onPickAsk, onJumpToAnoms }: RequestsSegmentProps): JSX.Element {
  return (
    <div className="lead-panel__segment" data-panel-body="requests">
      {/* 收起面板、换一段不算离开这个项目：新动态只读不记离开 */}
      <SinceSection project={project} ws={ws} oneLine recordLeave={false} onJumpToAnoms={onJumpToAnoms} />
      <YouSection project={project} isDisconnected={offline} onPickAsk={onPickAsk} />
      <RequestsPanelPart ws={ws} part="doing" />
      <AsksNext project={project} />
      <RequestsPanelPart ws={ws} part="folds" />
      <IssuesLink project={project} ws={ws} />
    </div>
  );
}

export default RequestsSegment;
