import { useEffect, useRef, type JSX } from 'react';
import { Text } from '../../parts/Text';
import { agoText } from './IssueRow';
import { PROGRESS_WORD, type IssueRecord, type LeadAskTarget } from './model';

export interface IssueDetailProps {
  issue: IssueRecord;
  /** sheet：窄屏全屏；dock：宽屏停靠在右侧（#1658 起两种都是面板样子：白底、标题加圆形关闭键） */
  mode: 'sheet' | 'dock';
  leadAsk: LeadAskTarget | null;
  onClose: () => void;
  onAskLead: (issue: IssueRecord) => void;
  onGoAnswer: (issue: IssueRecord, ask: LeadAskTarget) => void;
}

export function IssueDetail(props: IssueDetailProps): JSX.Element {
  const { issue, mode, leadAsk, onClose, onAskLead, onGoAnswer } = props;
  const closeRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    if (mode === 'sheet') closeRef.current?.focus();
  }, [mode]);

  const ago = agoText(issue.updated_ago);
  const prs = issue.prs ?? [];

  return (
    <aside
      className={`issue-detail issue-detail--${mode}`}
      data-testid="issue-detail"
      data-mode={mode}
      aria-label="工单详情"
    >
      <header className="issue-detail__head">
        <span className="issue-detail__status">{PROGRESS_WORD[issue.progress]}</span>
        <button ref={closeRef} type="button" className="issue-detail__close" aria-label="关闭" onClick={onClose}>
          <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
            <path d="M6 6l12 12M18 6L6 18" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
          </svg>
        </button>
      </header>
      <h2 className="issue-detail__title">
        <Text>{issue.title}</Text>
      </h2>
      {issue.stage ? (
        <p className="issue-detail__line">
          <Text>{issue.stage}</Text>
        </p>
      ) : null}
      {issue.ask && issue.progress === 'decide' ? (
        <p className="issue-detail__line issue-detail__ask">
          <span className="issue-row__ask-label">要你决定：</span>
          <Text>{issue.ask}</Text>
        </p>
      ) : null}
      {issue.relay ? (
        <p className="issue-detail__line">
          <Text>{issue.relay}</Text>
        </p>
      ) : null}
      <dl className="issue-detail__facts">
        <dt>编号</dt>
        <dd>
          <a href={issue.url} target="_blank" rel="noopener noreferrer">
            {`#${issue.number}`}
          </a>
        </dd>
        <dt>项目</dt>
        <dd>
          <Text>{issue.project ?? ''}</Text>
        </dd>
        {ago ? (
          <>
            <dt>更新</dt>
            <dd>
              <Text>{ago}</Text>
            </dd>
          </>
        ) : null}
        {issue.labels.length > 0 ? (
          <>
            <dt>标签</dt>
            <dd>
              <Text>{issue.labels.join('、')}</Text>
            </dd>
          </>
        ) : null}
        {prs.length > 0 ? (
          <>
            <dt>PR</dt>
            <dd>
              {prs.map((pr) => (
                <a key={pr.number} href={pr.url} target="_blank" rel="noopener noreferrer">
                  {`#${pr.number} ${pr.state}`}
                </a>
              ))}
            </dd>
          </>
        ) : null}
      </dl>
      <div className="issue-detail__actions">
        {issue.progress === 'decide' && leadAsk ? (
          <button type="button" className="issue-row__action" onClick={() => onGoAnswer(issue, leadAsk)}>
            去回答
          </button>
        ) : (
          <button type="button" className="issue-row__action" onClick={() => onAskLead(issue)}>
            问领队
          </button>
        )}
      </div>
    </aside>
  );
}

export default IssueDetail;
