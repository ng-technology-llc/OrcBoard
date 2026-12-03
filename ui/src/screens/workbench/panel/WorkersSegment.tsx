/**
 * 「工人和需求」面板的「工人」段（#1642）：
 * 异常（标题黑字，只有记号和「无人处理」琥珀，#1548；「转给领队」填进当前页面上的发送框；有人处理的 N 处折起）
 * → 进度（在做、在等、排队的单，每张一行写标题、单号、阶段，下面是在做的工人：时长、打开终端、点开看详情）
 * → 其余工人（工作中的逐个列，其余按去向折组；已完成的可关窗口）→ 存储清理。
 * 内容组件沿用 side/status 的异常、side/progress、side/workers，本段只排先后。
 * 不变式：除 as const 外没有类型断言。
 */

import type { JSX } from 'react';
import type { Project } from '../../../api/types';
import { AnomaliesSection } from '../side/status/AnomaliesSection';
import { ProgressSection } from '../side/progress/ProgressSection';

/** 无人处理的异常标题后面那个琥珀色的词（#1548） */
const UNATTENDED_TAIL = (
  <>
    {' '}
    <span className="lp-anom-word" data-tone="amber">
      无人处理
    </span>
  </>
);

export interface WorkersSegmentProps {
  project?: Project;
  ws: string;
  offline: boolean;
  /** 「转给领队」把话填进发送框之后 */
  onFilled: () => void;
}

export function WorkersSegment({ project, ws, offline, onFilled }: WorkersSegmentProps): JSX.Element {
  return (
    <div className="lead-panel__segment" data-panel-body="workers">
      <AnomaliesSection project={project} isDisconnected={offline} unattendedTail={UNATTENDED_TAIL} onFilled={onFilled} />
      <ProgressSection project={project} ws={ws} isDisconnected={offline} resourcesLabel="存储清理" />
    </div>
  );
}

export default WorkersSegment;
