import React from 'react';
import type { Agent, Project } from '../../../../api/types';
import { getProjectWorkers } from '../../../../model/counts';
import { isWorking, requests, type IssueStepResult } from '../../../../model/progress';
import { Text } from '../../../../parts/Text';
import { WorkerRows } from '../../../../parts/worker-row';
import WorkersBlock, { openFromRow, toRowAgent } from '../workers/WorkersBlock';

export interface ProgressSectionProps {
  project?: Project;
  ws: string;
  isDisconnected?: boolean;
  /** 完整简报（窄于 1280）里的那一份：工人行点开的详情要记着从全文来（3.7） */
  fromFull?: boolean;
  /** 末尾工人块去存储清理那个按钮的字（「工人和需求」面板写「存储清理」，#1642）；不给照旧 */
  resourcesLabel?: string;
}

const numbersOf = (steps: readonly IssueStepResult[]): string => steps.map((s) => ` #${s.n}`).join('');
/** 领队直接派出的工人没挂在需求上，行上注明这一点（与首页「进行中」同一口径，#1572） */
const DIRECT_NOTE = '领队直接派出';

/**
 * 工作台右栏「进度」块（#1438）：第一行计数「在做 N · 在等 N · 排队 N」，下面每张一行，数和行数对得上。
 * 每行是标题和单号，下一行是现在这一步：在做写阶段（如「实现中」），领队直接派出的写「领队直接派出 · 阶段」（只写标题、单号和这一句，工人仍在末尾的工人块），下面是谁在做（工人行，行内的查看终端等操作保留）；
 * 在等写在等什么；排队写排在哪张单后面。最后是没有列在上面的工人（调研、方案等），用工人块的末尾一份（WorkersBlock rest）。
 * 行的样式用现状栏现成的清单（ls-items、ls-t、ls-sub），本块不另写样式，免得工作台首屏变大（#1298 的余量）。
 * 数字只经 model/progress.requests 取，去向只经 model/progress 判定，本块不自己算。
 */
export function ProgressSection({
  project,
  ws,
  isDisconnected = false,
  fromFull = false,
  resourcesLabel,
}: ProgressSectionProps): React.JSX.Element {
  const { segments, direct } = requests(project);
  const { doing, stalled, queued } = segments;
  const all = project ? getProjectWorkers(project) : [];
  // 在做的行里列出的工人：工人块末尾的那一份不再列他们，点工人行时也按它找窗格
  const doers: Agent[] = [];
  // 在做 = 挂在需求上在做的单 + 领队直接派出的工人（#1572，与首页「进行中」同一口径，rules.md「状态怎么判」）
  const doingRow = (item: { steps: IssueStepResult[] }, now: (live: IssueStepResult[]) => string) => {
    const live = item.steps.filter((s) => s.live);
    const agents = all.filter((a) => isWorking(a) && live.some((s) => s.n === a.worker_issue));
    doers.push(...agents);
    return { num: numbersOf(live), now: now(live), agents };
  };
  // 领队直接派出的行只写标题、单号和注明；工人仍留在末尾的工人块里（现有页面与用例都在那里找他们）
  const directRow = (item: { steps: IssueStepResult[] }) => {
    const live = item.steps.filter((s) => s.live);
    const agents: Agent[] = [];
    return { num: numbersOf(live), now: `${DIRECT_NOTE} · ${live[0]?.stage ?? ''}`, agents };
  };
  const rows = [
    // 在做的单至少有一步有人在做（model/progress.requests），这一步的阶段就是现在这一步
    ...doing.map((item) => ({ item, group: 'doing', isDirect: false, ...doingRow(item, (live) => live[0]?.stage ?? '') })),
    ...direct.map((item) => ({
      item,
      group: 'doing',
      isDirect: true,
      ...directRow(item),
    })),
    ...stalled.map((item) => ({ item, group: 'waiting', isDirect: false, num: numbersOf(item.steps), now: item.why, agents: [] })),
    ...queued.map((item) => ({
      item,
      group: 'queued',
      isDirect: false,
      num: numbersOf(item.steps),
      now: item.after ? `排在 #${item.after.n} 之后` : '排队中',
      agents: [],
    })),
  ];
  const count = `在做 ${doing.length + direct.length} · 在等 ${stalled.length} · 排队 ${queued.length}`; // copy-ok: 定好的计数用语（#1438），与「进行中」「等待」不同

  return (
    <section data-lead-block="progress" aria-label="进度">
      {/* 进度是一个区（22 加粗），和待办、异常、需求同一级（#1494） */}
      <div className="ls-reg-h">
        <h2>进度</h2>
      </div>
      <div className="ls-sub" data-testid="progress-count">
        {count}
      </div>
      {rows.length > 0 ? (
        <ul
          className="ls-items"
          onClick={(e) => {
            if (!isDisconnected) openFromRow(e, doers, fromFull);
          }}
        >
          {rows.map(({ item, group, num, now, agents, isDirect }) => (
            <li className="pg-row" key={item.id} data-group={group} data-direct={isDirect || undefined}>
              <div className="ls-t">
                <Text>{item.title || '（没有标题）'}</Text>
                <span className="ls-sub">{num}</span>
              </div>
              <div className="ls-sub">
                <Text>{now}</Text>
              </div>
              {agents.length > 0 ? <WorkerRows agents={agents.map(toRowAgent)} /> : null}
            </li>
          ))}
        </ul>
      ) : null}
      <WorkersBlock
        ws={ws}
        rest
        fromFull={fromFull}
        listed={new Set(doers.map((a) => a.name))}
        resourcesLabel={resourcesLabel}
      />
    </section>
  );
}

export default ProgressSection;
