/**
 * CI 队列的小部件：任务的一项、池的一区、横幅与页头。
 * 数据全部来自 model.ts 的视图模型，这里只负责摆放。
 * 不变式：没有类型断言（as const 除外）。
 */

import React, { Component, type ReactNode } from 'react';
import { useFold } from '../../parts/list';
import { StatusWord } from '../../parts/words';
import { Text } from '../../parts/Text';
import type { BannerLine, CiView, JobView, PoolView, SubPart } from './model';
import { secondsAgoText } from './format';

interface ItemBoundaryState {
  failed: boolean;
}

/** 一项画不出来时只这一项换成「这一项没加载出来」，其余项照常（整页的 LoadErrorBoundary 只在整页出错时接手） */
class ItemBoundary extends Component<{ children: ReactNode }, ItemBoundaryState> {
  override state: ItemBoundaryState = { failed: false };

  static getDerivedStateFromError(): ItemBoundaryState {
    return { failed: true };
  }

  override render(): ReactNode {
    if (this.state.failed) {
      return (
        <div className="ci-job ci-job--static">
          <span className="ci-job-title">这一项未加载出来</span>
        </div>
      );
    }
    return this.props.children;
  }
}

function SubPartContent({ part }: { part: SubPart }): React.JSX.Element {
  if (!part.runs || part.runs.length === 0) return <Text>{part.text}</Text>;
  return (
    <>
      {part.runs.map((r, idx) =>
        r.mono ? (
          <span key={`${idx}-${r.text}`} className="ci-mono">
            <Text>{r.text}</Text>
          </span>
        ) : (
          <Text key={`${idx}-${r.text}`}>{r.text}</Text>
        ),
      )}
    </>
  );
}

function SubLine({ parts }: { parts: SubPart[] }): React.JSX.Element | null {
  if (parts.length === 0) return null;
  return (
    <span className="ci-sub">
      {parts.map((p, i) => (
        <React.Fragment key={`${i}-${p.text}`}>
          {i > 0 ? <span className="ci-sep"> · </span> : null}
          <span
            className={['ci-part', p.mono ? 'ci-mono' : '', p.amber ? 'ci-amber' : '']
              .filter(Boolean)
              .join(' ')}
          >
            <SubPartContent part={p} />
          </span>
        </React.Fragment>
      ))}
    </span>
  );
}

export interface JobItemProps {
  job: JobView;
  offline: boolean;
  /** 只有任务能整块打开 GitHub 页；卡住的运行没有链接，只能展开看 */
  linkable?: boolean;
}

export function JobItem(props: JobItemProps): React.JSX.Element {
  return (
    <ItemBoundary>
      <JobItemBody {...props} />
    </ItemBoundary>
  );
}

function JobItemBody({ job, offline, linkable = true }: JobItemProps): React.JSX.Element {
  const body = (
    <>
      <span className="ci-job-title">
        <Text>{job.title}</Text>
      </span>
      <span className="ci-job-line">
        <SubLine parts={job.sub} />
        {job.status ? (
          <span className="ci-job-status">
            <StatusWord
              tone={job.status.tone}
              mark={job.status.mark}
              word={job.status.word}
              offline={offline}
              data-testid="ci-status"
            />
          </span>
        ) : null}
      </span>
      {job.workers.length > 0 ? (
        <span className="ci-job-workers">
          工人：
          {job.workers.map((w, i) => (
            <React.Fragment key={`${i}-${w.name}`}>
              {i > 0 ? ' ' : null}
              <span className="ci-mono">
                <Text>{w.name}</Text>
              </span>
              {w.label ? (
                <>
                  {' '}
                  <Text>{w.label}</Text>
                </>
              ) : null}
            </React.Fragment>
          ))}
          {job.workersMore > 0 ? ` 另有 ${job.workersMore} 个` : ''}
        </span>
      ) : null}
    </>
  );
  if (!linkable) {
    return <div className="ci-job ci-job--static">{body}</div>;
  }
  return (
    <a className="ci-job" href={job.href} target="_blank" rel="noreferrer" data-ci-job={job.key}>
      {body}
    </a>
  );
}

/** 排队中那一区里的一段（等待上一次同类运行结束、等待批准、即将开始……）：有项才画 */
export function JobGroup({
  title,
  note,
  items,
  offline,
  mark,
  markTone,
  count,
  unit,
  segment = false,
}: {
  title: string;
  note?: string;
  items: JobView[];
  offline: boolean;
  mark: string;
  markTone?: 'amber';
  count: number;
  unit: string;
  /** 外面的「排队中」已是 h3 段名（一栏）时，这里降一级 */
  segment?: boolean;
}): React.JSX.Element | null {
  if (items.length === 0 && count === 0) return null;
  const Title = segment ? 'h4' : 'h3';
  return (
    <div className="ci-segment">
      <Title className="ci-group-title">
        <span className={markTone === 'amber' ? 'ci-mark ci-amber' : 'ci-mark'} aria-hidden="true">
          {mark}{' '}
        </span>
        {title} {count} {unit}
      </Title>
      {note ? <p className="ci-note">{note}</p> : null}
      <div className="ci-items">
        {items.map((j) => (
          <JobItem key={j.key} job={j} offline={offline} />
        ))}
      </div>
    </div>
  );
}

export interface PoolBlockProps {
  pool: PoolView;
  /**
   * 窄屏（一栏，#2358）：三组机器合在「机器」那一块里，每组是块里的一段：
   * 不再自己画白卡，组名是 17 加粗的段名（h3），段与段之间 24。宽屏照旧每组一张卡、区名 20。
   */
  segment?: boolean;
}

export function PoolBlock({ pool, segment = false }: PoolBlockProps): React.JSX.Element {
  const Title = segment ? 'h3' : 'h2';
  return (
    <section
      className={segment ? 'ci-region ci-pool ci-segment-block' : 'ci-region ci-pool card'}
      aria-label={pool.label}
      data-pool={pool.key}
    >
      <Title className={segment ? 'ci-group-title ci-pool-title' : 'ci-region-title'}>
        <Text>{pool.label}</Text>
        {pool.headline ? <span className="ci-region-note"> {pool.headline}</span> : null}
      </Title>
      {pool.notes.map((n) => (
        <p key={n} className="ci-note ci-amber-note">
          <Text>{n}</Text>
        </p>
      ))}
      {pool.lines.map((line) => (
        <p key={line.text} className={`ci-pool-line ci-tone-${line.tone}`}>
          <Text>{line.text}</Text>
        </p>
      ))}
    </section>
  );
}

export interface BannersProps {
  banners: BannerLine[];
}

export function Banners({ banners }: BannersProps): React.JSX.Element | null {
  if (banners.length === 0) return null;
  return (
    <div className="ci-banners" role="status" data-ci-banners="true">
      {banners.map((b) => (
        <p key={b.key} className="ci-banner">
          <span className="ci-banner-mark" aria-hidden="true">
            ▲{' '}
          </span>
          <Text>{b.text}</Text>
        </p>
      ))}
    </div>
  );
}

export interface HeaderProps {
  view: CiView;
  summaryLine: string;
}

/**
 * 页头：摘要一行，更新时间只写「N 秒前更新」「N 分钟前更新」这一种（#1542）。
 * 数据的确切时刻放在时间的 title 里（悬停可见），超时提示、本轮读取进行多久各自另起一行。
 * 窄屏（#2358）不用这一整块：摘要并进「队列 N」组标题下面，更新时间（HeadTime）是最后一块的最后几行。
 */
export function Header({ view, summaryLine }: HeaderProps): React.JSX.Element {
  return (
    <header className="ci-head" data-ci-head="true">
      <p className="ci-head-summary">{summaryLine}</p>
      <HeadTime view={view} />
    </header>
  );
}

export interface HeadTimeProps {
  view: CiView;
}

/** 更新时间「N 秒前更新」，以及超时提示、本轮读取进行多久（各自一行）；什么都没有时不画 */
export function HeadTime({ view }: HeadTimeProps): React.JSX.Element | null {
  const lines: { key: string; text: string }[] = [];
  if (view.hasData && view.ageNote) lines.push({ key: 'late', text: view.ageNote });
  if (view.scanNote) lines.push({ key: 'scan', text: view.scanNote });
  if (!view.hasData && lines.length === 0) return null;
  return (
    <div className={`ci-head-time${view.ageBold ? ' ci-head-time--bold' : ''}`}>
      {view.hasData ? (
        <p className="ci-head-line">
          <time className="ci-head-ago" title={`${view.clock} 更新`}>
            {`${secondsAgoText(view.ageSec)}更新`}
          </time>
        </p>
      ) : null}
      {lines.map((l) => (
        <p key={l.key} className={`ci-head-line ci-head-${l.key}`}>
          <Text>{l.text}</Text>
        </p>
      ))}
    </div>
  );
}

export interface CiFoldProps {
  /** 折叠状态按这个 id 记（同一页里唯一），按钮 id 是 group-toggle-<id> */
  id: string;
  label: ReactNode;
  children: ReactNode;
}

/**
 * 页底的折叠入口（docs/design/rules.md「折叠入口」）：整行可点，正文字，行尾 ▸／▾，不画上边线。
 * 点开后内容在这一行下面原位展开，焦点留在这一行上。
 */
export function CiFold({ id, label, children }: CiFoldProps): React.JSX.Element {
  const fold = useFold('ci', id);
  return (
    <div className="ci-fold" data-group-id={id}>
      <button
        type="button"
        id={`group-toggle-${id}`}
        className="ci-fold-row"
        aria-expanded={fold.isOpen}
        onClick={fold.toggle}
      >
        <span className="ci-fold-text">{label}</span>
        <span className="ci-fold-arrow" aria-hidden="true">
          {fold.isOpen ? '▾' : '▸'}
        </span>
      </button>
      {fold.isOpen ? <div className="ci-fold-body">{children}</div> : null}
    </div>
  );
}

export function headerSummaryOf(view: CiView): string {
  if (!view.hasData) return view.noDataText;
  const parts = [view.summary, ...view.extras].filter((s) => s !== '');
  return parts.join(' · ');
}

/** 页底：卡住的运行、跟踪的仓库。两栏是最近完成下面单独一个分组；一栏（inBlock）并进最近完成那一块，是它的最后几行 */
export function FooterBlock({ view, inBlock = false }: { view: CiView; inBlock?: boolean }): React.JSX.Element | null {
  const stuckTitle = `另有 ${view.stuck.length} 个运行在 GitHub 上显示为排队中，但从未生成任务（最早创建于 ${view.stuckEarliest}），不占运行器`;
  const repos = view.repoNames.length;
  const hasRepos = repos > 0 || view.repoNotes.length > 0;
  if (view.stuck.length === 0 && !hasRepos) return null;
  return (
    <div className={inBlock ? 'ci-footer ci-footer--in-block' : 'ci-footer group'}>
      {view.stuck.length > 0 ? (
        <CiFold id="stuck" label={stuckTitle}>
          <div className="ci-items">
            {view.stuck.map((job) => (
              <div key={job.key} className="ci-job ci-job--static">
                <span className="ci-job-title"><Text>{job.title}</Text></span>
                {job.details.map((d) => (
                  <span key={d} className="ci-job-line">
                    <Text>{d}</Text>
                  </span>
                ))}
              </div>
            ))}
          </div>
        </CiFold>
      ) : null}
      {hasRepos ? (
        <CiFold id="repos" label={`跟踪的仓库 ${repos} 个`}>
          {repos > 0 ? (
            <p className="ci-note ci-foot-repos">
              本页跟踪这些仓库（{repos} 个）：<Text>{view.repoNames.join('、')}</Text>。
            </p>
          ) : null}
          {view.repoNotes.map((n) => (
            <p key={n} className="ci-note ci-foot-repos">
              <Text>{n}</Text>
            </p>
          ))}
        </CiFold>
      ) : null}
    </div>
  );
}

/**
 * 一栏的一组（#2358）：组标题 17 加粗在白块外上方，下面一个白块（.card）。
 * head 放组标题那一行和它下面的说明行（摘要、横幅），都在白块外、组标题和白块之间。
 */
export function NarrowGroup({
  id,
  title,
  head,
  children,
  className = '',
  blockProps,
}: {
  id: string;
  title: string;
  head?: ReactNode;
  children?: ReactNode;
  className?: string;
  blockProps?: Record<string, string>;
}): React.JSX.Element {
  return (
    <section className={`ci-region ci-group ${className}`.trim()} aria-labelledby={id}>
      {head ?? (
        <h2 id={id} className="group-title ci-group-head">
          {title}
        </h2>
      )}
      {children ? (
        <div className="card ci-block" {...blockProps}>
          {children}
        </div>
      ) : null}
    </section>
  );
}
