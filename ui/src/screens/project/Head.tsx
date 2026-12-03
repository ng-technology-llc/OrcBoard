/**
 * 项目页页头（#1655，样稿 A）：页面上只留状态句（「N 个问题待回答」可点，看守程序有问题时句末带 ▲）、
 * 领队待定事项一句、项目摘要、领队冲突提示（有才出现），右边一个「领队对话 ›」进聊天页。
 * 仓库链接和数据新旧、没有仓库的提示、刷新、领队一行、看守程序收进「项目信息 ▸」折叠入口，展开状态按项目记住。
 * 断线时刷新停用并写明原因。
 * 不变式：没有类型断言（as const 除外）；画面不引用别的画面。
 */

import { useEffect, useRef, useState, type JSX } from 'react';
import { useAction } from '../../actions/useAction';
import { refreshAction } from '../../actions/refresh';
import type { Board, Project } from '../../api/types';
import { countsOf } from '../../model/counts';
import { useFold } from '../../parts/list';
import { Text } from '../../parts/Text';
import { useWidth } from '../../ui/breakpoints';
import { useClaimPageHead } from '../../ui/PageHead';
import {
  conflictNoticeOf,
  decisionTextOf,
  githubViewOf,
  leadLineOf,
  subtitleOf,
  watchdogLineOf,
  watchdogTroubleOf,
} from './headModel';
import './head.css';

export interface HeadProps {
  project: Project;
  board: Board | null | undefined;
  disconnected: boolean;
}

function GithubBar({ project, board, disconnected }: HeadProps): JSX.Element | null {
  const [now] = useState<number>(() => Date.now());
  const refresh = useAction(refreshAction, { isOffline: disconnected });
  const view = githubViewOf(project, board, now);
  const buttonRef = useRef<HTMLButtonElement | null>(null);
  const keepFocus = useRef<boolean>(false);
  const busy = refresh.isLoading;
  // 刷新时按钮停用会丢焦点（Safari 点按钮本来就不给它焦点）；请求结束后把焦点还给它，免得键盘用户从头来
  useEffect(() => {
    if (!busy && keepFocus.current) {
      keepFocus.current = false;
      buttonRef.current?.focus();
    }
  }, [busy]);
  if (!view) return null;
  const off = refresh.disabled || busy;
  return (
    <div className="head-github" data-github="">
      <a href={view.url} target="_blank" rel="noreferrer" className="head-repo">
        {view.repo} ↗
      </a>
      {view.fresh ? (
        <span className={view.stale ? 'head-fresh head-fresh--stale' : 'head-fresh'}>
          <Text>{view.fresh}</Text>
        </span>
      ) : null}
      <button
        type="button"
        className="head-refresh"
        ref={buttonRef}
        disabled={off}
        title={refresh.disabled ? (refresh.disabledReason ?? undefined) : undefined}
        onClick={() => {
          keepFocus.current = true;
          void refresh.run({ project: project.id });
        }}
      >
        {busy ? '刷新中…' : '刷新'}
      </button>
      {refresh.errorMessage ? <span className="head-error">{refresh.errorMessage}</span> : null}
    </div>
  );
}

/** 「项目信息 ▸」里的几行：没有仓库的提示、仓库和刷新、领队一行、看守程序一行 */
function InfoBody(props: HeadProps & { id: string }): JSX.Element {
  const { project, id } = props;
  const lead = leadLineOf(project);
  const watchdog = watchdogLineOf(project, Date.now());
  return (
    <div id={id} className="head-info" data-project-info="">
      {project.repo ? null : <p className="head-note">这个项目没有 GitHub 仓库</p>}
      <GithubBar {...props} />
      {lead ? (
        <div className="head-lead" data-lead-line="">
          <span className="head-tag">领队</span>
          <Text className="head-mono">{lead.name}</Text>
          <span className={`head-state head-state--${lead.tone}${lead.inferred && lead.tone === 'ink' ? ' head-state--inferred' : ''}`}>
            <Text>{lead.state}</Text>
          </span>
          {lead.model ? (
            <span className="head-model">
              <Text>{lead.model}</Text>
            </span>
          ) : null}
        </div>
      ) : null}
      {watchdog ? (
        <p className={`head-watchdog${project.watchdog?.state === 'stopped' ? ' head-watchdog--stopped' : ''}`} data-watchdog="">
          <Text>{watchdog}</Text>
        </p>
      ) : null}
    </div>
  );
}

export function Head(props: HeadProps): JSX.Element {
  useClaimPageHead();
  // 窄屏顶栏里已有一个页名标记，只在宽屏给这个 h1 加（一页一个）
  const { isNarrow } = useWidth();
  const { project, board } = props;
  const conflict = conflictNoticeOf(project);
  const subtitle = subtitleOf(project);
  const decision = decisionTextOf(project);
  const trouble = watchdogTroubleOf(project, Date.now());
  const asking = countsOf(board).byProject[project.id]?.asking ?? 0;
  const [open, toggle] = useFold('project-head', `${project.id}:info`, false);
  const infoId = `project-info-${project.id}`;

  return (
    <header className="head" data-project-head="">
      <h1 className="head-name" data-page-title={isNarrow ? undefined : 'true'}>
        <Text>{project.name}</Text>
      </h1>
      <div className="head-top">
        <p className="head-status" data-status-line="">
          <span className={`head-subtitle head-subtitle--${subtitle.tone}`} data-subtitle="">
            <Text>{subtitle.text}</Text>
          </span>
          {asking > 0 ? (
            <span className="head-asking" data-asking="">
              <a href={`#inbox?ws=${encodeURIComponent(project.id)}`}>{asking} 个问题待回答</a>
            </span>
          ) : null}
          {trouble ? (
            <span className="head-trouble" data-watchdog-trouble="" title={trouble}>
              <span aria-hidden="true">▲</span>
              <span className="head-sr">看守程序有问题，详情在项目信息里</span>
            </span>
          ) : null}
        </p>
        {project.lead ? (
          <a className="head-chat" data-lead-chat="" href={`#leads/${encodeURIComponent(project.id)}`}>
            领队对话 <span aria-hidden="true">›</span>
          </a>
        ) : null}
      </div>
      {decision ? (
        <p className="head-decide" data-decide="">
          <Text>{decision}</Text>
        </p>
      ) : null}
      <p className="head-summary" data-summary="">
        <Text>{project.summary || '—'}</Text>
      </p>
      {conflict ? (
        <p className="head-conflict" data-lead-conflict="">
          <Text>{conflict}</Text>
        </p>
      ) : null}
      <button
        type="button"
        className="head-info-toggle"
        data-project-info-toggle=""
        aria-expanded={open}
        aria-controls={open ? infoId : undefined}
        onClick={toggle}
      >
        <span>项目信息</span>
        <span aria-hidden="true">{open ? '▾' : '▸'}</span>
      </button>
      {open ? <InfoBody {...props} id={infoId} /> : null}
    </header>
  );
}

export default Head;
