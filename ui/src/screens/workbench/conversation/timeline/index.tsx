/**
 * 工作台「对话时间线」块。工作台根用 import.meta.glob 挂载本目录的 index.tsx。
 * 读看板里 ws 对应项目的领队；没有领队就不渲染。
 * 待回答的卡按题的时刻插进对话里（#697、#1197）：卡的数据和画法由工作台根在父层交进来（`cards`），
 * 本块只负责按时刻把它们排进记录流——对话块和答题卡块互不引用。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useMemo } from 'react';
import { useBoard } from '../../../../api/board';
import { countsOf } from '../../../../model/counts';
import { Timeline } from './Timeline';
import type { TimelineCard } from './buildItems';

export interface BlockProps {
  ws: string;
  /** 工作台根在父层算好的卡：按题的时刻排进对话，已经在提醒条处展开的只留一行摘要 */
  cards?: readonly TimelineCard[];
}

export default function Block(props: BlockProps) {
  const { data, isDisconnected } = useBoard();
  const lead = data?.board?.projects.find((p) => p.id === props.ws)?.lead ?? null;
  const asking = useMemo(() => countsOf(data).byProject[props.ws]?.asking ?? 0, [data, props.ws]);
  if (!lead || !lead.pane) return null;
  return <Timeline key={lead.pane} lead={lead} asking={asking} offline={isDisconnected} cards={props.cards} />;
}
