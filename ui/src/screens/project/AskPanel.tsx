/**
 * 工单行里「去回答」展开的答题卡：就地显示领队的那道题（用 cards/ask 的答题卡），
 * 「稍后决定」把这道题放一放、换成队列里的下一道。展开时焦点落在卡上；
 * 状态只记在本面板里，别的项目的看板数据变了不会把它冲掉。
 * 不变式：没有类型断言（as const 除外）；画面不引用别的画面。
 */

import { useEffect, useRef, useState, type JSX } from 'react';
import { Card } from '../../cards/registry';
import type { Project } from '../../api/types';
import { askKey } from './ledgerModel';

export interface AskPanelProps {
  project: Project;
  /** 从哪道题开始（工单行上记的 ask_id）；没有就从第一道开始 */
  askId: string | null;
  offline: boolean;
}

type AskItem = NonNullable<NonNullable<Project['lead']>['report']>['asks'][number]; // copy-ok: 访问后端数据结构字段

export function AskPanel({ project, askId, offline }: AskPanelProps): JSX.Element | null {
  const asks: readonly AskItem[] = project.lead?.report?.asks ?? [];
  const start = Math.max(
    0,
    asks.findIndex((a, i) => askKey(a, i) === askId),
  );
  const [index, setIndex] = useState<number>(start);
  const ref = useRef<HTMLDivElement | null>(null);
  const current = asks[index % Math.max(asks.length, 1)];

  useEffect(() => {
    ref.current?.focus();
  }, [index]);

  if (!current || !project.lead) return null;
  return (
    <div className="ledger-answer" ref={ref} tabIndex={-1} data-ledger-answer="">
      <Card
        kind="ask"
        ask={current}
        pane={project.lead.pane}
        projectName={project.name}
        order={(index % asks.length) + 1}
        offline={offline}
      />
      {asks.length > 1 ? (
        <button
          type="button"
          className="ledger-action"
          disabled={offline}
          onClick={() => setIndex((i) => (i + 1) % asks.length)}
        >
          稍后决定
        </button>
      ) : null}
    </div>
  );
}

export default AskPanel;
