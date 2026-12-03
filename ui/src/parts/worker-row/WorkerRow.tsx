import React from 'react';
import { Text } from '../Text';
import { StatusWord } from '../words/StatusWord';
import { RoleTag } from '../tags/RoleTag';
import { ModelName } from '../tags/ModelName';
import { MachineTag } from '../tags/MachineTag';
import { TerminalBlock } from './TerminalBlock';
import { atLeastSpan, liveLineOf, workerDescriptor } from './format';
import type { WorkerRowAgent } from './types';
import './worker-row.css';

export interface WorkerRowProps {
  agent: WorkerRowAgent;
  /** 终端块是否展开（打开终端） */
  open: boolean;
  /** 展开的终端是否在刷新；为 false 且 open 时显示「已暂停 · 点此继续」 */
  live: boolean;
  /** 点「打开终端」 */
  onToggle: () => void;
  /** 暂停时点「已暂停 · 点此继续」 */
  onResume?: () => void;
}

/**
 * 工人一行：名字、角色、在做的事、状态词、已持续时长、模型，
 * 下面一行现状；有窗格的可以「打开终端」，终端在这一行原位展开。
 * 不认识画面；展开与刷新由外面（WorkerRows）决定。
 */
export function WorkerRow({ agent, open, live, onToggle, onResume }: WorkerRowProps): React.JSX.Element {
  const descriptor = workerDescriptor(agent);
  const liveLine = liveLineOf(agent);
  const where = agent.worker_issue
    ? `#${agent.worker_issue}${agent.brief ? ` ${agent.brief}` : ''}`
    : agent.brief ?? '';
  const hasPane = Boolean(agent.pane);

  return (
    <li className="wr" data-state={descriptor.kind} data-testid="worker-row">
      <div className="wr-main">
        <div className="wr-who">
          <Text className="wr-name">{agent.name}</Text>
          <MachineTag row={agent} />
          {agent.role ? <RoleTag role={agent.role} /> : <RoleTag name={agent.name} />}
        </div>
        {where ? <Text as="div" className="wr-where">{where}</Text> : null}
        <div className="wr-state">
          <StatusWord status={descriptor} />
          {typeof agent.for_seconds === 'number' ? (
            <span className="wr-time">{atLeastSpan(agent.for_seconds, agent.exact)}</span>
          ) : null}
          {agent.model ? <ModelName model={agent.model} /> : null}
        </div>
        {liveLine ? (
          <div className="wr-live" data-testid="worker-live">
            <Text className="wr-live-text">{liveLine.text}</Text>
            {liveLine.readNote ? <Text className="wr-live-stale">{liveLine.readNote}</Text> : null}
          </div>
        ) : null}
        {hasPane ? (
          <button
            type="button"
            className="wr-term-btn"
            aria-expanded={open}
            onClick={onToggle}
          >
            打开终端 <span aria-hidden="true">{open ? '▾' : '▸'}</span>
          </button>
        ) : null}
      </div>
      {open && hasPane && agent.pane ? (
        <TerminalBlock pane={agent.pane} live={live} onResume={onResume} />
      ) : null}
    </li>
  );
}
