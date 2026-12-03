import type { JSX } from 'react';
import { Text } from '../../parts/Text';
import { PROGRESS_WORD, ROW_MARK, type IssueRecord, type LeadAskTarget } from './model';
import { doersLineOf, type IssueDoer } from './issueDoers';

export interface IssueRowProps {
  issue: IssueRecord;
  /** 接单的工人和去向（#1303）：写在行上，照项目页工单行的写法 */
  doers?: readonly IssueDoer[];
  selected: boolean;
  leadAsk: LeadAskTarget | null;
  onOpen: (issue: IssueRecord) => void;
  onAskLead: (issue: IssueRecord) => void;
  onGoAnswer: (issue: IssueRecord, ask: LeadAskTarget) => void;
}

/** 「12 分钟前」这类相对时间；接口给的是秒数 */
export function agoText(seconds: number | null): string {
  if (seconds === null || !Number.isFinite(seconds)) return '';
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s} 秒前`;
  if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
  if (s < 86400) return `${Math.floor(s / 3600)} 小时前`;
  return `${Math.floor(s / 86400)} 天前`;
}

export function IssueRow(props: IssueRowProps): JSX.Element {
  const { issue, selected, leadAsk, onOpen, onAskLead, onGoAnswer } = props;
  const progress = issue.progress;
  const decide = progress === 'decide';
  const ago = agoText(issue.updated_ago);
  const doersLine = doersLineOf(props.doers ?? []);

  let decision: JSX.Element | null = null;
  let action: JSX.Element | null = null;
  if (decide && leadAsk) {
    decision = (
      <span className="issue-row__ask">
        <span className="issue-row__ask-label">要你决定：</span>
        <Text>{issue.ask ?? ''}</Text>
      </span>
    );
    action = (
      <button type="button" className="issue-row__action" onClick={() => onGoAnswer(issue, leadAsk)}>
        去回答
      </button>
    );
  } else if (decide) {
    // 只有领队明确标了要你决定的单才有「问领队」；看板猜出来的等待不显示任何提示和按钮
    decision = (
      <span className="issue-row__ask">
        <span className="issue-row__ask-label">要你决定：</span>
        <Text>{issue.ask?.trim() || '领队未写明，前往工作台询问'}</Text>
      </span>
    );
    action = (
      <button type="button" className="issue-row__action" onClick={() => onAskLead(issue)}>
        问领队
      </button>
    );
  }

  return (
    <div
      className={`issue-row issue-row--${progress}${selected ? ' is-selected' : ''}`}
      data-key={issue.key}
      data-progress={progress}
    >
      <div className="issue-row__main">
        <span className={`issue-mark issue-mark--${progress}`} aria-hidden="true">
          {ROW_MARK[progress]}
        </span>
        <div className="issue-row__body">
          <button
            type="button"
            className="issue-row__title"
            title={issue.title_src}
            aria-pressed={selected}
            onClick={() => onOpen(issue)}
          >
            <Text>{issue.title}</Text>
          </button>
          {/* 一行只放一个看得见的记号（#1543）：状态由行首记号和分组标题表达，状态词只留给读屏（记号对读屏是隐藏的） */}
          <span className="issue-row__status visually-hidden">{PROGRESS_WORD[progress]}</span>
          {decision ? (
            <div className="issue-row__decision">
              {decision}
              {action}
            </div>
          ) : null}
          {doersLine ? (
            <span className="issue-row__doers" data-testid="issue-doers">
              <Text>{doersLine}</Text>
            </span>
          ) : null}
          {issue.relay ? (
            <span className="issue-row__sub">
              <Text>{issue.relay}</Text>
            </span>
          ) : null}
          <div className="issue-row__foot">
            <span className="issue-row__meta">
              {issue.project ? (
                // W9（#1536）：工单编号在不同仓库会重复，行上要看得出是哪个项目；项目名打头，后面各项之间的「·」由样式画
                <span className="issue-row__project" data-testid="issue-project">
                  <Text>{issue.project}</Text>
                </span>
              ) : null}
              {/* 阶段和状态词一样（「未开始」）就不再写一遍：一行只放一个看得见的状态（#1543） */}
              {issue.stage && progress !== 'closed' && issue.stage !== PROGRESS_WORD[progress] ? (
                <span className="issue-row__stage">
                  <Text>{issue.stage}</Text>
                </span>
              ) : null}
              {ago ? (
                <span className="issue-row__ago">
                  <Text>{ago}</Text>
                </span>
              ) : null}
            </span>
            <a className="issue-row__num" href={issue.url} target="_blank" rel="noopener noreferrer">
              {`#${issue.number}`}
            </a>
          </div>
        </div>
      </div>
    </div>
  );
}

export default IssueRow;
