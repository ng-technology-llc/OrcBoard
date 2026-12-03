/**
 * 工作台「页头与简报」块。工作台根用 import.meta.glob 挂载本目录的 index.tsx。
 * 读看板数据（/api/board）里 ws 对应的项目，取它的领队；没有领队或项目时不渲染。
 * 不变式：没有类型断言（as const 除外）。
 * 简报「展开／收起」的状态放在这里：1280–1919 宽有待答题时，收起状态下页头的现状行也一起藏起来、领队那一行挪到标题行，
 * 所以状态要页头和简报共用（#1154）。收起时藏哪些内容由 header.css 的媒体查询决定。
 * 1024 起换成宽屏页头 WideHeader（#1645）：只有居中的头像、名字、一行状态和右上角「⋯」，简报在「工人和需求」面板「领队」段。
 * 窄于 1024 的块式工作台没有面板，照旧是现状一句加「设置 ▾」（workbench.css 收窄的那一套）。
 */

import { useState } from 'react';
import { useBoard } from '../../../api/board';
import { countProjectAsking } from '../../../model/counts';
import { useWidth } from '../../../ui/useWidth';
import { LeadHeader } from './LeadHeader';
import { Brief } from './Brief';
import { WideHeader } from './WideHeader';
import './header.css';

export interface BlockProps {
  ws: string;
}

export default function Block(props: BlockProps) {
  const { data, isDisconnected } = useBoard();
  const [expanded, setExpanded] = useState(false);
  // 1024 起（不是 isNarrow）是宽屏页头，和工作台根挂「工人和需求」面板的分界同一个（layout.ts）
  const { isNarrow } = useWidth();
  const project = data?.board?.projects.find((p) => p.id === props.ws) ?? null;
  const lead = project?.lead ?? null;
  if (!project || !lead) return null;
  if (!isNarrow) {
    return (
      <div className="wb-block wb-block--wide">
        <WideHeader ws={props.ws} project={project} lead={lead} offline={isDisconnected} />
      </div>
    );
  }
  // 和答题卡同一个口径（model/counts）：有待你回答的问题
  const asking = countProjectAsking(project) > 0;
  const className = ['wb-block', asking ? 'is-asking' : '', expanded ? 'is-expanded' : ''].filter(Boolean).join(' ');
  const toggle = () => setExpanded((v) => !v);
  return (
    <div className={className}>
      <LeadHeader ws={props.ws} projectName={project.name} lead={lead} board={data} offline={isDisconnected} />
      <Brief ws={props.ws} lead={lead} doneLog={project.done_log} offline={isDisconnected} expanded={expanded} onToggleExpanded={toggle} />
    </div>
  );
}
