/**
 * 首页工人（#1650）：卡下「✻ N 个工人工作中 ▸」（宽屏「工人 · N 个工作中，共 M 个 ▸」）展开后的内容：
 * 工作中的逐个列出，其余按去向折起；点工人行看详情。行头的数由 HomeRight 写，这里不再写区标题。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import React from 'react';
import { PLACES } from '../../model/progress';
import { formatDuration } from './home-utils';
import { atLeastSpan } from '../../parts/worker-row/format';
import { Text } from '../../parts/Text';
import { RoleTag } from '../../parts/tags/RoleTag';
import { ModelName } from '../../parts/tags/ModelName';
import { MachineTag, machineTagRowOf } from '../../parts/tags/MachineTag';
import { MoreToggle } from './HomeProgress';
import type { HomeWorkerItem } from './home-types';

/**
 * 工人名：远程 agent（#2616）在名字后面带机器名标签，名字和标签包成不折行的一段，放不下时标签省略号截断；
 * 本机工人只有名字，和原来一样。
 */
function WorkerName({ w }: { w: HomeWorkerItem }): React.JSX.Element {
  const name = <Text as="span" className="home-worker-name">{w.name}</Text>;
  const remote = machineTagRowOf(w.rawAgent);
  if (!remote) return name;
  return (
    <span className="mtag-group">
      {name}
      <MachineTag row={remote} />
    </span>
  );
}

export interface HomeWorkersProps {
  working: HomeWorkerItem[];
  byBucket: Record<string, HomeWorkerItem[]>;
  totalWorkers: number;
  expandedSections: Record<string, boolean>;
  onToggleFold: (key: string) => void;
  isTall?: boolean;
}

export function HomeWorkers({
  working,
  byBucket,
  totalWorkers,
  expandedSections,
  onToggleFold,
  isTall = false,
}: HomeWorkersProps): React.JSX.Element {
  const workerLimit = isTall ? 12 : 6;
  const isWorkersExpanded = Boolean(expandedSections['workers']);
  const visibleWorkers = isWorkersExpanded ? working : working.slice(0, workerLimit);

  const handleOpenWorker = (paneOrName: string) => {
    const cur = window.location.hash || '#';
    const clean = cur.replace(/[?&]detail=[^&]*/g, '');
    const sep = clean.includes('?') ? '&' : '?';
    window.location.hash = `${clean}${sep}detail=worker:${encodeURIComponent(paneOrName)}`;
  };

  return (
      <section className="home-workers" data-home-block="workers" aria-label="工人">
        {working.length > 0 ? (
          <ul className="home-workers__list">
            {visibleWorkers.map((w) => (
              <li key={w.key} className="home-item">
                <button
                  type="button"
                  className="home-worker-btn"
                  onClick={() => handleOpenWorker(w.rawAgent.pane || w.name)}
                >
                  <div className="home-worker-head">
                    <WorkerName w={w} />
                    <RoleTag name={w.name} />
                    {/* 第二行按段换行：「项目 · 时长 · 模型」放不下时整段挪到下一行，不在段中间断开（#1546） */}
                    <span className="home-worker-meta">
                      <Text as="span" className="home-worker-seg">{w.projectName}</Text>
                      <span className="home-worker-seg"> · {atLeastSpan(w.forSeconds, w.exact, formatDuration)}</span>
                      {w.model ? <span className="home-worker-seg"> · <ModelName model={w.model} /></span> : null}
                    </span>
                  </div>
                  <div className="home-worker-step">
                    {w.waitsBackground ? (
                      `○ 等待后台任务${w.waitingCount > 0 ? `（${w.waitingCount} 个）` : ''}`
                    ) : (
                      <span>✻ <Text as="span">{w.step}</Text></span>
                    )}
                  </div>
                </button>
              </li>
            ))}
            {working.length > workerLimit ? (
              <MoreToggle
                open={isWorkersExpanded}
                restText={`其余 ${working.length - workerLimit} 个`}
                onToggle={() => onToggleFold('workers')}
              />
            ) : null}
          </ul>
        ) : totalWorkers === 0 ? (
          <p className="home-sec__empty">没有工人</p>
        ) : null}

        {/* 非工作中的工人按 bucket 折起 */}
        <div className="home-worker-places">
          {PLACES.filter((b) => b !== '工作中').map((bucket) => {
            const list = byBucket[bucket] || [];
            if (list.length === 0) return null;
            const foldKey = `place-${bucket}`;
            const isOpen = Boolean(expandedSections[foldKey]);

            return (
              <div key={bucket} className="home-fold-sec">
                <button
                  type="button"
                  className="home-fold-toggle"
                  aria-expanded={isOpen}
                  onClick={() => onToggleFold(foldKey)}
                >
                  <span className="home-mark home-mark--gray">○</span>
                  <span className="home-fold-title">
                    {bucket} {list.length} 个
                  </span>
                  <span className="home-fold-arrow">{isOpen ? '▾' : '▸'}</span>
                </button>
                {isOpen ? (
                  <ul className="home-fold-content">
                    {list.map((w) => (
                      <li key={w.key} className="home-item">
                        <button
                          type="button"
                          className="home-worker-btn"
                          onClick={() => handleOpenWorker(w.rawAgent.pane || w.name)}
                        >
                          <div className="home-worker-head">
                            <WorkerName w={w} />
                            <RoleTag name={w.name} />
                            <Text as="span" className="home-worker-meta">{w.projectName}</Text>
                          </div>
                          {w.step ? (
                            <div className="home-worker-step">
                              <Text as="span">{w.step}</Text>
                            </div>
                          ) : null}
                        </button>
                      </li>
                    ))}
                  </ul>
                ) : null}
              </div>
            );
          })}
        </div>
      </section>
  );
}
