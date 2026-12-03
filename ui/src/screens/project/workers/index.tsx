/**
 * 项目页「工人」块。读看板里 ws 对应项目的工人：默认只写一句概况（「N 个工作中，共 M 个」），
 * 点「逐个查看」才逐行列出（工作中的在前，其余按去向各成一段；打开终端在原位展开）；
 * 接力等待的工单另起一行说明，不混在工人名单里。
 * 挂载点：项目页根用 import.meta.glob 挂载本目录的 index.tsx（默认导出 Block({ ws })）。
 * 不变式：没有类型断言（as const 除外）；只经 useBoard 取数。
 */

import React from 'react';
import { useBoard } from '../../../api/board';
import { useFold } from '../../../parts/list';
import { Text } from '../../../parts/Text';
import { WorkerRows } from '../../../parts/worker-row';
import { foldTextOf, relayLineOf, workersViewOf, type WorkersView } from './view';
import './workers.css';

export interface BlockProps {
  ws: string;
}

/** 「逐个查看」按钮和展开的名单。展开状态按项目存进 useFold，刷新后保持；按钮位置不变，焦点留在按钮上。 */
function WorkerList({ ws, view }: { ws: string; view: WorkersView }): React.JSX.Element {
  const [open, toggle] = useFold('project-workers', `${ws}:all`, false);
  const panelId = `project-workers-list-${ws}`;
  return (
    <div className="ow-list">
      <button
        type="button"
        className="ow-fold-toggle"
        data-testid="worker-expand"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={toggle}
      >
        <Text>{open ? '收起' : '逐个查看'}</Text> <span aria-hidden="true">{open ? '▾' : '▸'}</span>
      </button>
      {open ? (
        <div id={panelId} className="ow-fold-body" data-testid="worker-list">
          {view.working.length > 0 ? <WorkerRows agents={view.working} /> : null}
          {view.folds.map((group) => (
            <div key={group.kind} className="ow-group" data-testid="worker-group" data-kind={group.kind}>
              <p className="ow-group-head"><Text>{foldTextOf(group)}</Text></p>
              <WorkerRows agents={group.agents} />
            </div>
          ))}
        </div>
      ) : null}
    </div>
  );
}

export default function Block({ ws }: BlockProps): React.JSX.Element | null {
  const { data } = useBoard();
  if (!data) {
    return (
      <section className="owner-workers card" aria-labelledby="owner-workers-heading">
        <h2 id="owner-workers-heading" className="ow-heading">工人</h2>
        <p className="ow-summary">读取中…</p>
      </section>
    );
  }
  const project = data.board?.projects.find((p) => p.id === ws) ?? null;
  if (!project) return null;

  const view = workersViewOf(project);
  const total = view.working.length + view.folds.reduce((n, group) => n + group.agents.length, 0);
  return (
    <section className="owner-workers card" aria-labelledby="owner-workers-heading" data-testid="project-workers">
      <h2 id="owner-workers-heading" className="ow-heading">工人</h2>
      <p className="ow-summary" data-testid="worker-summary"><Text>{view.summary}</Text></p>
      {view.relayWaiting > 0 ? (
        <p className="ow-relay" data-testid="worker-relay"><Text>{relayLineOf(view.relayWaiting)}</Text></p>
      ) : null}
      {total > 0 ? <WorkerList ws={ws} view={view} /> : null}
    </section>
  );
}

export { Block };
