import React, { useEffect, useState } from 'react';
import { WorkerRow } from './WorkerRow';
import type { WorkerRowAgent } from './types';

/** 同时在刷新的终端块上限；超过时最早展开的那个暂停（B-workbench-707）。 */
export const LIVE_TERMINAL_LIMIT = 3;

export interface WorkerRowsProps {
  agents: readonly WorkerRowAgent[];
  /** 同时刷新的终端数，默认 3 */
  liveLimit?: number;
  /** 工人的稳定键，默认用窗格名，没有窗格则用名字 */
  keyOf?: (agent: WorkerRowAgent) => string;
}

function defaultKey(agent: WorkerRowAgent): string {
  return agent.pane || agent.name;
}

/**
 * 工人一行的清单：管理哪些终端块展开、哪些在刷新。
 * 展开顺序按打开的先后；最新的 liveLimit 个在刷新，更早的暂停，
 * 点「已暂停 · 点此继续」会让它成为最新的一个。
 * 展开状态留在这里，看板刷新时（agents 换了新对象）不会丢。
 */
export function WorkerRows({
  agents,
  liveLimit = LIVE_TERMINAL_LIMIT,
  keyOf = defaultKey,
}: WorkerRowsProps): React.JSX.Element {
  const [order, setOrder] = useState<string[]>([]);
  const keys = agents.map(keyOf);
  const keysSignature = keys.join('\n');
  const opened = order.filter((key) => keys.includes(key));

  // 工人不在页面上了，它的终端块跟着关掉；这样它再出现时不会自己展开。
  useEffect(() => {
    const present = keysSignature.split('\n');
    setOrder((prev) => {
      const next = prev.filter((key) => present.includes(key));
      return next.length === prev.length ? prev : next;
    });
  }, [keysSignature]);
  const live = opened.slice(-liveLimit);

  const toggle = (key: string): void => {
    setOrder((prev) =>
      prev.includes(key) ? prev.filter((k) => k !== key) : [...prev, key],
    );
  };

  const resume = (key: string): void => {
    setOrder((prev) => [...prev.filter((k) => k !== key), key]);
  };

  return (
    <ul className="wr-list" data-testid="worker-rows">
      {agents.map((agent) => {
        const key = keyOf(agent);
        const isOpen = opened.includes(key);
        const isLive = live.includes(key);
        return (
          <WorkerRow
            key={key}
            agent={agent}
            open={isOpen}
            live={isLive}
            onToggle={() => toggle(key)}
            onResume={isOpen && !isLive ? () => resume(key) : undefined}
          />
        );
      })}
    </ul>
  );
}
