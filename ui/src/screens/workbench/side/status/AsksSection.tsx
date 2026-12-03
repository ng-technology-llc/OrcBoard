import React from 'react';
import type { Project } from '../../../../api/types';
import { getLeadReportNext } from '../../../../api/guards';
import { RequestsMain } from '../requests/RequestsBlock';
import { tallScreen, useWindowValue } from '../use-window-value';

interface AsksSectionProps {
  project?: Project;
  ws: string;
  isDisconnected?: boolean;
}

/** 领队的「接下来」：领队没有写下一步时整段不出现（#1494，空段不占地方）。「工人和需求」面板也用这一份（#1642） */
export const AsksNext: React.FC<{ project?: Project }> = ({ project }) => {
  const nextList = getLeadReportNext(project?.lead);
  const nextLimit = useWindowValue(tallScreen) ? 6 : 3; // 高屏多列几条
  const visibleNext = nextList.slice(0, nextLimit);
  if (visibleNext.length === 0) return null;
  return (
    <div className="lp-asks-next-blk">
      <div className="ls-seg-h">
        <h3>接下来</h3>
      </div>
      <ul className="ls-items">
        {visibleNext.map((item, idx) => (
          <li key={idx}>
            <div className="ls-t">{item}</div>
          </li>
        ))}
      </ul>
    </div>
  );
};

/** 本项目的工单（未结的 GitHub 工单数，和折起的「你交代的事已完成」不是一个东西）；链接带上项目 */
export const IssuesLink: React.FC<{ project?: Project; ws: string }> = ({ project, ws }) => {
  const openIssuesCount =
    project?.glance?.open ??
    (project?.rows?.filter((r) => r.type === 'item' && r.status !== 'done')?.length ?? 0);
  return (
    <div className="lp-asks-issues-blk">
      {openIssuesCount > 0 ? (
        <a
          href={`#/issues?ws=${encodeURIComponent(ws)}`}
          className="lp-issues-link ls-t"
          style={{ display: 'inline-flex', padding: '8px 0' }}
        >
          本项目的工单 {openIssuesCount} 项
        </a>
      ) : (
        <div className="ls-t" style={{ padding: '8px 0' }}>
          本项目没有工单
        </div>
      )}
    </div>
  );
};

/**
 * 现状块里的「你交代的事」：进行中、待领队确认（同一份数据、同一组 跟进，见 RequestsMain），
 * 后面是领队的「接下来」和「本项目的工单」入口。其余折起的几段你交代的事在 FoldsSection。
 */
export const AsksSection: React.FC<AsksSectionProps> = ({ project, ws }) => {
  return (
    <section className="lp-asks lp-asks-blk" data-lead-block="asks">
      <RequestsMain ws={ws} />
      <AsksNext project={project} />
      <IssuesLink project={project} ws={ws} />
    </section>
  );
};
