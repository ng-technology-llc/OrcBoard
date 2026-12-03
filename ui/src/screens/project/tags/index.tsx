/**
 * 项目页标签块（#1657 起只写领队和简报一句，并进 #1563）：领队名、实心「领队」标签、模型名，后面是领队的简报。
 * 工人名单和任务行的工人链路不在这里列：工人只在工人块里出现一次，工单上是谁在做写在工单进度里。
 * 挂载点：项目页根用 import.meta.glob 挂载本目录的 index.tsx（默认导出 Block({ ws })）。
 * 不变式：没有类型断言（as const 除外）；只经 useBoard 取数。
 */

import React, { useMemo } from 'react';
import { useBoard } from '../../../api/board';
import { ModelName } from '../../../parts/tags/ModelName';
import { RoleTag } from '../../../parts/tags/RoleTag';
import { Text } from '../../../parts/Text';
import './tags.css';

export interface LeadHeaderProps {
  name: string;
  model?: string | null;
  headline?: string | null;
}

/**
 * 页面头部领队角色标签与模型 (B-project-006, B-project-610)
 */
export function LeadHeader({
  name,
  model,
  headline,
}: LeadHeaderProps): React.JSX.Element {
  return (
    <div className="project-lead-row" data-testid="lead-header">
      <div className="lead-who">
        <span>
          <Text>{name}</Text>
        </span>
        {/* 规则 B-project-006 & B-project-610: 实心反色背景领队角色标签 */}
        <RoleTag role={{ kind: 'lead', word: '领队' }} />{/* copy-ok: 角色标识符 */}
        {model ? <ModelName model={model} /> : null}
      </div>
      {headline ? (
        <span className="lead-headline">
          <Text>{headline}</Text>
        </span>
      ) : null}
    </div>
  );
}

export interface ProjectTagsBlockProps {
  ws: string;
  disabled?: boolean;
}

/** 项目页标签块：领队和简报一句；没有领队时整块不画 */
export function ProjectTagsBlock({ ws }: ProjectTagsBlockProps): React.JSX.Element | null {
  const { data } = useBoard();

  const currentProject = useMemo(() => {
    return data?.board?.projects?.find((p) => p.id === ws);
  }, [data, ws]);

  const leadInfo = useMemo(() => {
    if (!currentProject) return null;
    if (currentProject.lead) {
      return {
        name: currentProject.lead.tab_label || currentProject.lead.name || currentProject.id,
        model: currentProject.lead.model,
        headline: currentProject.lead.report?.headline,
      };
    }
    const leadAgent = currentProject.all_agents?.find((a) => a.role?.kind === 'lead'); // copy-ok: 角色标识符
    if (leadAgent) {
      return {
        name: leadAgent.name,
        model: leadAgent.model,
        headline: leadAgent.brief,
      };
    }
    return null;
  }, [currentProject]);

  if (!leadInfo) return null;
  return (
    <div className="project-tags-container" data-testid="project-tags-block" data-ws={ws}>
      <LeadHeader name={leadInfo.name} model={leadInfo.model} headline={leadInfo.headline} />
    </div>
  );
}

/**
 * 项目页各块约定挂点默认导出
 */
export default function Block(props: {
  ws: string;
  disabled?: boolean;
}): React.JSX.Element | null {
  const { isDisconnected } = useBoard();
  return (
    <ProjectTagsBlock
      ws={props.ws}
      disabled={props.disabled ?? isDisconnected}
    />
  );
}
