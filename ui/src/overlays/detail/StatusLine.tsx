/**
 * 侧栏顶部状态行：「✻ 实现中 · 38 分钟 · 工单 #596」，下面紧跟正在执行的一步。
 * 记号和状态词来自 model/status.ts 的五档表，不在这里另写一份。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { ReactElement } from 'react';
import type { StatusDescriptor } from '../../model/status';
import { MachineTag, type MachineTagRow } from '../../parts/tags/MachineTag';
import { atLeastSpan } from '../../parts/worker-row/format';

export interface StatusLineProps {
  descriptor: StatusDescriptor;
  /** 已持续的秒数，没有则不写时长 */
  forSeconds?: number | null;
  /** 时长起点是否精确；为 false 时时长前写「至少」（#2656） */
  exact?: boolean | null;
  /** 所在工单号，有则写「工单 #N」 */
  issue?: number | null;
  /** 正在执行的一步，如「正在执行命令：跑整套检查 · 已 42 秒」 */
  step?: string | null;
  /** 远程 agent 的行（#2616）：状态行后面带机器名标签；本机为空，什么都不多画 */
  machine?: MachineTagRow | null;
}

export function statusLineText({ descriptor, forSeconds, exact, issue }: StatusLineProps): string {
  const parts = [`${descriptor.mark} ${descriptor.word}`];
  if (forSeconds != null && forSeconds > 0) parts.push(atLeastSpan(forSeconds, exact));
  if (issue != null) parts.push(`工单 #${issue}`);
  return parts.join(' · ');
}

export function StatusLine(props: StatusLineProps): ReactElement {
  const { descriptor, step, machine } = props;
  return (
    <div className="detail-status" data-tone={descriptor.tone} data-testid="detail-status">
      <p className="detail-status__line">
        {statusLineText(props)}
        {machine?.remote ? <>{' '}<MachineTag row={machine} /></> : null}
      </p>
      {step ? <p className="detail-status__step">{step}</p> : null}
    </div>
  );
}
